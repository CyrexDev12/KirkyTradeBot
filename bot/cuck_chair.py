"""``/sendtocuckchair``: bench every bot except oil. Administrator only, in the configured server."""
from __future__ import annotations

import discord
from discord import app_commands

from .oil_live import OilLivePermissionRequired
from .paper import publication_embed

FOOTER = "🥩 Beef Kirkey · paper desks"


def cuck_chair_card(data, *, release=False):
    desks = data["desks"]
    benched = [d for k, d in desks.items() if k != "oil" and d["paused"]]
    running = [d for k, d in desks.items() if not d["paused"]]
    if release:
        title = "🪑 Out of the cuck chair" if not data["cuck_chair"] else "🪑 Still in the cuck chair"
        lead = "The cuck chair's benches are lifted. Bots paused for another reason stay paused."
    else:
        title = "🪑 Sent to the cuck chair"
        lead = ("Every bot except oil stops opening new trades. Open positions are still managed, exited and "
                "settled, so nothing is stranded. Oil (the cuck rule and the live pilot) keeps trading.")
    fields = [("Benched", "\n".join(f"⏸️ {d['name']}" + (f" · _{d['reason']}_" if d["reason"] else "")
                                    for d in benched) or "None"),
              ("Trading", "\n".join(f"▶️ {d['name']}" for d in running) or "None")]
    if not release:
        fields.append(("Undo", "`/sendtocuckchair release:True`"))
    return {"title": title, "description": lead, "fields": fields, "footer": FOOTER}


def register_cuck_chair_command(bot):
    def admin(interaction):
        if not bot.guild_id or interaction.guild_id != bot.guild_id or not interaction.permissions.administrator:
            raise OilLivePermissionRequired("/sendtocuckchair requires Administrator in the configured server.")
        return True

    @bot.tree.command(name="sendtocuckchair", description="Stop every bot except oil from opening new trades")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(release="Lift the cuck chair and let the other bots trade again")
    @app_commands.check(admin)
    async def send_to_cuck_chair(interaction: discord.Interaction, release: bool = False):
        await interaction.response.defer(thinking=True)
        data = await bot.api.cuck_chair(str(interaction.user.id), release=release)
        await interaction.followup.send(embed=publication_embed(cuck_chair_card(data, release=release)))

    return send_to_cuck_chair
