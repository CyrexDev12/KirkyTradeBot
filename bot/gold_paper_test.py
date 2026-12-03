"""Discord monitoring for the Gold execution paper account."""

from typing import Literal

import discord
from discord import app_commands

from .oil_live import OilLivePermissionRequired, send_trade_history
from .oil_paper_test import PaperExecutionPublisher, send_paper_chart, status_card
from .paper import channel_issue, publication_embed

ROUTE = "gold-paper"
CURSORS = "gold_paper_test_cursors"
DESK = "Gold paper"
FOOTER = "PAPER ONLY · Gold execution test · Simulated orders and fills"
ELIGIBLE = "Eligible while Gold live entries are paused"


class GoldPaperTestPublisher(PaperExecutionPublisher):
    def __init__(self, api, posts, publisher, guild_id):
        super().__init__(lambda *args, **kwargs: api.gold_paper_test(*args, **kwargs), posts, publisher, guild_id,
                         route=ROUTE, cursors=CURSORS, desk=DESK, footer=FOOTER, eligible=ELIGIBLE)


def register_gold_paper_test_commands(bot):
    group = app_commands.Group(name=ROUTE, description="Monitor the Gold execution paper account",
                               guild_only=True, default_permissions=discord.Permissions(administrator=True))

    def admin(interaction):
        if not bot.guild_id or interaction.guild_id != bot.guild_id or not interaction.permissions.administrator:
            raise OilLivePermissionRequired("Gold paper commands require Administrator in the configured server.")
        return True

    @group.command(name="channel", description="Set the channel for Gold paper orders, fills, and activity")
    @app_commands.check(admin)
    async def channel(interaction: discord.Interaction, destination: discord.TextChannel):
        if issue := channel_issue(interaction, destination):
            await interaction.response.send_message(issue, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        posted = await bot.gold_paper_test_publisher.configure(destination.id)
        message = f"Gold paper updates will post in {destination.mention}."
        if not posted:
            message += " The initial account snapshot is queued for retry."
        await interaction.followup.send(message, ephemeral=True)

    @group.command(name="status", description="See Gold paper entry eligibility, buying power, and realized P&L")
    @app_commands.check(admin)
    async def status(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        data = await bot.api.gold_paper_test("/status")
        channel_id = bot.paper_posts.channels(interaction.guild_id).get(ROUTE)
        card = status_card(data, channel_id, desk=DESK, footer=FOOTER, eligible=ELIGIBLE)
        await interaction.followup.send(embed=publication_embed(card), ephemeral=True)

    @group.command(name="chart", description="Chart the Gold paper balance and realized P&L in Arizona time")
    @app_commands.describe(time="Time range to display (default 24h)")
    @app_commands.check(admin)
    async def chart(interaction: discord.Interaction,
                    time: Literal["1h", "6h", "12h", "24h", "7d", "30d", "all"] = "24h"):
        await send_paper_chart(interaction, bot.api.gold_paper_test, time,
                               title="PAPER ONLY · Gold execution test", filename="gold-paper-test.png")

    @group.command(name="history", description="See the last 10 filled Gold execution paper entries")
    @app_commands.check(admin)
    async def history(interaction: discord.Interaction):
        await send_trade_history(interaction, bot.api.gold_paper_test,
                                 title="Gold paper · Trade history", footer=FOOTER)

    bot.tree.add_command(group)
