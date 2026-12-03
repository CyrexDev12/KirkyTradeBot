"""Administrator controls for Gold and Natural Gas paper-entry halts."""
from __future__ import annotations

from discord import app_commands

from .oil_live import OilLivePermissionRequired
from .paper import publication_embed

FOOTER = "🥩 Beef Kirkey · paper desks"


def cuck_chair_card(data, *, release=False):
    desks = data["desks"].values()
    benched = [d for d in desks if d["paused"]]
    unpaused = [d for d in desks if not d["paused"]]
    if release:
        title = "🪑 Out of the cuck chair"
        lead = "Entry halts set by the cuck chair were lifted."
    elif data["cuck_chair"]:
        title = "🪑 Sent to the cuck chair"
        lead = "Gold and Natural Gas entries are paused. Existing positions still exit and settle."
    else:
        title = "🪑 Gold and Natural Gas already paused"
        lead = "Both desks already have entry halts."
    fields = [("Entry halts", "\n".join(f"⏸️ {d['name']}" + (f" · _{d['reason']}_" if d["reason"] else "")
                                        for d in benched) or "None"),
              ("Entries unpaused", "\n".join(d["name"] for d in unpaused) or "None")]
    if not release and data["cuck_chair"]:
        fields.append(("Undo", "`/sendtocuckchair release:True`"))
    return {"title": title, "description": lead + " Oil uses separate controls.", "fields": fields, "footer": FOOTER}


def register_cuck_chair_command(bot):
    def admin(interaction):
        if not bot.guild_id or interaction.guild_id != bot.guild_id or not interaction.permissions.administrator:
            raise OilLivePermissionRequired("/sendtocuckchair requires Administrator in the configured server.")
        return True

    @bot.tree.command(name="sendtocuckchair", description="Pause new Gold and Natural Gas paper trades")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(release="Lift the Gold and Natural Gas halts set by this command")
    @app_commands.check(admin)
    async def send_to_cuck_chair(interaction: discord.Interaction, release: bool = False):
        await interaction.response.defer(thinking=True)
        data = await bot.api.cuck_chair(str(interaction.user.id), release=release)
        await interaction.followup.send(embed=publication_embed(cuck_chair_card(data, release=release)))

    return send_to_cuck_chair
