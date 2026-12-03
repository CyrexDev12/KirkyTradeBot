"""Discord channel settings and durable delivery for parlay and model publications."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
import sqlite3

import discord
from discord import app_commands

logger = logging.getLogger(__name__)
MARKER = "pub "
ROUTE_NAMES = {"parlay": "🏈 Weekly NFL parlays",
               "players": "NFL player yardage picks",
               "chief": "🎖️ Chief Beef Kirkey (all-bot status + trade tracker)",
               "oil": "🛢️ WTI crude Up/Down paper picks + oil news",
               "gas": "🔥 Natural gas Up/Down paper picks + gas news"}


def utcnow():
    return datetime.now(timezone.utc)


class PaperPosts:
    """Per-guild channel routing and per-publication delivery records (bot-side state)."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS paper_channels (guild_id INTEGER NOT NULL, kind TEXT NOT NULL,
                    channel_id INTEGER NOT NULL, PRIMARY KEY (guild_id, kind));
                CREATE TABLE IF NOT EXISTS paper_posts (guild_id INTEGER NOT NULL, publication_id TEXT NOT NULL,
                    revision INTEGER NOT NULL, channel_id INTEGER NOT NULL, message_id INTEGER,
                    started_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 1, error TEXT,
                    PRIMARY KEY (guild_id, publication_id));
                CREATE TABLE IF NOT EXISTS crypto_cursors (guild_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS updown_cursors (guild_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS gold_cursors (guild_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS oil_cursors (guild_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS oil_info_cursors (guild_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS gold_live_cursors (guild_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS oil_live_cursors (guild_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS oil_paper_test_cursors (guild_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS oil_paper_test_notices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
                    health TEXT NOT NULL, payload TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS oil_paper_test_notices_guild ON oil_paper_test_notices(guild_id,id);
                CREATE TABLE IF NOT EXISTS gold_paper_test_cursors (guild_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS gold_paper_test_notices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
                    health TEXT NOT NULL, payload TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS gold_paper_test_notices_guild ON gold_paper_test_notices(guild_id,id);
                CREATE TABLE IF NOT EXISTS gas_cursors (guild_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS gas_info_cursors (guild_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL);
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def set_channel(self, guild_id, kind, channel_id):
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO paper_channels VALUES (?,?,?)", (guild_id, kind, channel_id))

    def routes(self, kind):
        with closing(self.connect()) as db:
            return [dict(r) for r in db.execute("SELECT * FROM paper_channels WHERE kind=?", (kind,))]

    def channels(self, guild_id):
        with closing(self.connect()) as db:
            return {r["kind"]: r["channel_id"] for r in
                    db.execute("SELECT * FROM paper_channels WHERE guild_id=?", (guild_id,))}

    def configured_nfl_routes(self):
        with closing(self.connect()) as db:
            return [r["kind"] for r in db.execute("SELECT DISTINCT kind FROM paper_channels "
                                                 "WHERE kind IN ('picks','updates','reports','parlay')")]

    def configure_crypto(self, guild_id, channel_id, latest_event_id, *, parlay_channel_id=None):
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO paper_channels VALUES (?,'crypto',?)", (guild_id, channel_id))
            if parlay_channel_id is not None:
                db.execute("INSERT OR REPLACE INTO paper_channels VALUES (?,'parlay',?)", (guild_id, parlay_channel_id))
            # First subscription starts with the next event. Switching channels keeps any pending deliveries.
            db.execute("INSERT OR IGNORE INTO crypto_cursors VALUES (?,?)", (guild_id, latest_event_id))

    def crypto_routes(self):
        with closing(self.connect()) as db:
            return [dict(r) for r in db.execute(
                "SELECT guild_id, channel_id, event_id FROM paper_channels JOIN crypto_cursors USING (guild_id) "
                "WHERE kind='crypto'")]

    def configure_oil_live(self, guild_id, channel_id, latest_event_id):
        self._configure_live("oil-live", "oil_live_cursors", guild_id, channel_id, latest_event_id)

    def configure_gold_live(self, guild_id, channel_id, latest_event_id):
        self._configure_live("gold-live", "gold_live_cursors", guild_id, channel_id, latest_event_id)

    def _configure_live(self, kind, cursors, guild_id, channel_id, latest_event_id):
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO paper_channels VALUES (?,?,?)", (guild_id, kind, channel_id))
            db.execute(f"INSERT OR IGNORE INTO {cursors} VALUES (?,?)", (guild_id, latest_event_id))

    PAPER_EXECUTION_TABLES = {
        "oil-paper-test": ("oil_paper_test_cursors", "oil_paper_test_notices"),
        "gold-paper": ("gold_paper_test_cursors", "gold_paper_test_notices"),
    }

    def observe_paper_execution(self, kind, guild_id, channel_id, health, card, *, subscribe_after=None):
        """Queue a snapshot on setup or heartbeat availability changes."""
        cursors, notices = self.PAPER_EXECUTION_TABLES[kind]
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if subscribe_after is not None:
                db.execute("INSERT OR REPLACE INTO paper_channels VALUES (?,?,?)", (guild_id, kind, channel_id))
                db.execute(f"INSERT OR IGNORE INTO {cursors} VALUES (?,?)", (guild_id, subscribe_after))
                db.execute(f"DELETE FROM {notices} WHERE guild_id=? AND channel_id<>? AND delivered=0",
                           (guild_id, channel_id))
            else:
                last = db.execute(f"SELECT health FROM {notices} WHERE guild_id=? ORDER BY id DESC LIMIT 1",
                                  (guild_id,)).fetchone()
                if last and last["health"] == health:
                    return
            db.execute(f"INSERT INTO {notices}(guild_id,channel_id,health,payload) VALUES(?,?,?,?)",
                       (guild_id, channel_id, health, json.dumps(card)))

    def paper_execution_notices(self, kind, guild_id, channel_id):
        _, notices = self.PAPER_EXECUTION_TABLES[kind]
        with closing(self.connect()) as db:
            return [(r["id"], json.loads(r["payload"])) for r in db.execute(
                f"SELECT id,payload FROM {notices} WHERE guild_id=? AND channel_id=? AND delivered=0 ORDER BY id",
                (guild_id, channel_id))]

    def finish_paper_execution_notice(self, kind, notice_id):
        _, notices = self.PAPER_EXECUTION_TABLES[kind]
        with closing(self.connect()) as db, db:
            db.execute(f"UPDATE {notices} SET delivered=1 WHERE id=?", (notice_id,))

    CURSOR_TABLES = ("updown_cursors", "gold_cursors", "oil_cursors", "oil_info_cursors", "gas_cursors",
                     "gas_info_cursors", "oil_live_cursors", "gold_live_cursors",
                     "oil_paper_test_cursors", "gold_paper_test_cursors")

    def desk_routes(self, kind, table):
        """Routes for a desk with a separate delivery cursor.
        The cursor is None until the publisher first sees the route, so a new channel starts fresh."""
        if table not in self.CURSOR_TABLES:
            raise ValueError(table)
        with closing(self.connect()) as db:
            return [dict(r) for r in db.execute(
                f"SELECT c.guild_id, c.channel_id, u.event_id FROM paper_channels c "
                f"LEFT JOIN {table} u USING (guild_id) WHERE c.kind=?", (kind,))]

    def advance_desk(self, table, guild_id, event_id):
        if table not in self.CURSOR_TABLES:
            raise ValueError(table)
        with closing(self.connect()) as db, db:
            db.execute(f"INSERT INTO {table} VALUES (?,?) ON CONFLICT(guild_id) "
                       "DO UPDATE SET event_id=max(event_id, excluded.event_id)", (guild_id, event_id))

    def updown_routes(self):
        return self.desk_routes("crypto", "updown_cursors")

    def advance_updown(self, guild_id, event_id):
        self.advance_desk("updown_cursors", guild_id, event_id)

    def advance_crypto(self, guild_id, event_id):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE crypto_cursors SET event_id=max(event_id, ?) WHERE guild_id=?", (event_id, guild_id))

    def post(self, guild_id, publication_id):
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM paper_posts WHERE guild_id=? AND publication_id=?",
                             (guild_id, publication_id)).fetchone()
            return dict(row) if row else None

    def begin(self, guild_id, publication_id, revision, channel_id, now):
        """Record intent before sending, so an ambiguous outcome can be reconciled after a crash."""
        with closing(self.connect()) as db, db:
            db.execute("""INSERT INTO paper_posts (guild_id,publication_id,revision,channel_id,started_at)
                          VALUES (?,?,?,?,?) ON CONFLICT(guild_id,publication_id) DO UPDATE SET
                          revision=excluded.revision, attempts=paper_posts.attempts+1, channel_id=excluded.channel_id""",
                       (guild_id, publication_id, revision, channel_id, now.isoformat()))
        return self.post(guild_id, publication_id)

    def done(self, guild_id, publication_id, revision, message_id):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE paper_posts SET message_id=?, revision=?, error=NULL WHERE guild_id=? AND publication_id=?",
                       (message_id, revision, guild_id, publication_id))

    def failed(self, guild_id, publication_id, error):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE paper_posts SET error=? WHERE guild_id=? AND publication_id=?",
                       (error, guild_id, publication_id))


def nonce(publication_id, guild_id):
    return hashlib.sha256(f"{guild_id}:{publication_id}".encode()).hexdigest()[:24]


def receipt(publication_id):
    return "#" + hashlib.sha256(publication_id.encode()).hexdigest()[:12]


def publication_embed(payload: dict, publication_id: str | None = None) -> discord.Embed:
    embed = discord.Embed(title=payload["title"][:256], description=(payload.get("description") or "")[:4000],
                          colour=0x5EA5E0)
    for name, value in (payload.get("fields") or [])[:20]:
        embed.add_field(name=str(name)[:256], value=str(value)[:1024] or "—", inline=False)
    footer = payload.get("footer") or "PAPER TRADING"
    if publication_id:
        footer += f" · {receipt(publication_id)}"
    embed.set_footer(text=footer[:2048])
    return embed


class PaperPublisher:
    def __init__(self, api, posts: PaperPosts, transport, clock=utcnow):
        self.api, self.posts, self.transport, self.clock = api, posts, transport, clock
        self.last_error = None

    async def tick(self, *, channels=None):
        configured = self.posts.configured_nfl_routes()
        channels = configured if channels is None else [channel for channel in channels if channel in configured]
        if not channels:
            return
        items = (await self.api.paper_outbox(channels=channels)).get("publications", [])
        for item in items:
            if item["channel"] not in channels:
                continue
            routes = self.posts.routes(item["channel"])
            if not routes:
                continue  # leave pending until a channel is configured
            ids, errors = [], []
            for route in routes:
                try:
                    ids.append(str(await self.deliver(route, item)))
                except Exception as exc:
                    errors.append(type(exc).__name__)
                    self.posts.failed(route["guild_id"], item["publication_id"], type(exc).__name__)
                    logger.warning("Paper publication %s failed (%s)", item["publication_id"], type(exc).__name__)
            if errors:
                self.last_error = f"Publication delivery failed ({', '.join(errors)})"
                await self.api.paper_ack(item["publication_id"], item["revision"], None, ",".join(errors))
            elif item.get("status") != "delivered":
                await self.api.paper_ack(item["publication_id"], item["revision"], ",".join(ids), None)

    async def deliver(self, route, item):
        guild_id, pid, revision = route["guild_id"], item["publication_id"], item["revision"]
        previous = self.posts.post(guild_id, pid)
        # A newly chosen parlay channel gets the current card, even when the
        # previous destination already received this week's publication.
        if item.get("kind") == "weekly_parlay" and previous and previous["channel_id"] != route["channel_id"]:
            pid = f"{pid}@{route['channel_id']}"
            previous = self.posts.post(guild_id, pid)
        embed = publication_embed(item["payload"], pid)
        if previous and previous["message_id"]:
            if previous["revision"] >= revision:
                return previous["message_id"]
            # Lifecycle update of an existing card: edit in place, never repost.
            await self.transport.edit(previous["channel_id"], previous["message_id"], embed)
            self.posts.done(guild_id, pid, revision, previous["message_id"])
            return previous["message_id"]
        if previous:  # an earlier attempt may have reached Discord
            existing = await self.transport.find_existing(previous["channel_id"], pid,
                                                          datetime.fromisoformat(previous["started_at"]))
            if existing:
                if previous["revision"] < revision:
                    await self.transport.edit(previous["channel_id"], existing, embed)
                self.posts.done(guild_id, pid, revision, existing)
                return existing
        row = self.posts.begin(guild_id, pid, revision, route["channel_id"], self.clock())
        message_id = await self.transport.send(row["channel_id"], embed, nonce(pid, guild_id))
        self.posts.done(guild_id, pid, revision, message_id)
        return message_id


class PaperTransport:
    def __init__(self, client):
        self.client = client

    async def channel(self, channel_id):
        channel = self.client.get_channel(channel_id) or await self.client.fetch_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            raise ValueError("Paper trading posts require a server text channel")
        return channel

    async def find_existing(self, channel_id, publication_id, started_at):
        channel = await self.channel(channel_id)
        markers = (f" · {receipt(publication_id)}", f" · {MARKER}{publication_id}")
        async for message in channel.history(limit=None, after=started_at - timedelta(seconds=5)):
            if message.author.id == self.client.user.id and any(
                    (e.footer.text or "").endswith(markers) for e in message.embeds):
                return message.id
        return None

    async def send(self, channel_id, embed, nonce_value):
        channel = await self.channel(channel_id)
        message = await channel.send(embed=embed, nonce=nonce_value, allowed_mentions=discord.AllowedMentions.none())
        return message.id

    async def edit(self, channel_id, message_id, embed):
        channel = await self.channel(channel_id)
        message = await channel.fetch_message(message_id)
        await message.edit(embed=embed)


def _money(value):
    v = float(value)
    return f"-${abs(v):,.2f}" if v < 0 else f"${v:,.2f}"


def account_text(a: dict) -> str:
    lines = [f"🏈 **NFL paper account · {_money(a['equity'])}**",
             f"Available {_money(a['available_cash'])} · set aside for orders {_money(a['reserved'])}",
             f"Closed trades {_money(a['realized_pnl'])} · open trades {_money(a['unrealized_pnl'])} in gains/losses"]
    for p in a["positions"]:
        lines.append(f"• {p['selected_outcome']} · {p['quantity']} shares worth {_money(p['net_liquidation_value'])} "
                     f"· `{p['trade_id']}`")
    for w in a["working_entries"]:
        lines.append(f"• Waiting to buy {w['remaining']} shares at {float(w['limit']) * 100:.0f}¢ · `{w['trade_id']}`")
    if a.get("paused"):
        lines.append(f"New entries paused: {a.get('pause_reason')}. Exits are still monitored.")
    if a.get("provisional"):
        lines.append("⏳ Some prices are delayed. The account value may change.")
    return "\n".join(lines)[:1900]


def channel_issue(interaction, channel):
    if channel.guild.id != interaction.guild_id:
        return "Choose a text channel in this server."
    perms = channel.permissions_for(interaction.guild.me)
    missing = [n.replace("_", " ") for n in ("view_channel", "send_messages", "embed_links", "read_message_history")
               if not getattr(perms, n)]
    if missing:
        return f"To post in {channel.mention}, I need " + ", ".join(missing) + "."


def register_paper_commands(bot, posts: PaperPosts):
    tree, api = bot.tree, bot.api

    @tree.command(name="parlay", description="See Kirkey’s weekly NFL parlays, leg odds, hit chances and payout multipliers")
    @app_commands.guild_only()
    async def parlay(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        data = await api.paper("/parlay")
        if data.get("card"):
            await interaction.followup.send(embed=publication_embed(data["card"]), ephemeral=True)
        else:
            await interaction.followup.send(data.get("message") or "This week’s parlays are still cooking. 🥩",
                                            ephemeral=True)

    group = app_commands.Group(name="paper-channels", description="Choose where parlays and model updates are posted",
                               guild_only=True, default_permissions=discord.Permissions(manage_guild=True))

    @group.command(name="setup", description="Choose a channel for the weekly NFL parlay board")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def setup_channels(interaction: discord.Interaction, parlay: discord.TextChannel):
        issue = channel_issue(interaction, parlay)
        if issue:
            await interaction.response.send_message(issue, ephemeral=True)
            return
        posts.set_channel(interaction.guild_id, "parlay", parlay.id)
        await interaction.response.send_message(f"🏈 Weekly parlay boards will post in {parlay.mention}.", ephemeral=True)

    @group.command(name="show", description="See which channels receive Beef Kirkey's updates")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def show_channels(interaction: discord.Interaction):
        configured = posts.channels(interaction.guild_id)
        lines = [name + " → " + (f"<#{configured[kind]}>" if kind in configured else "Choose a channel")
                 for kind, name in ROUTE_NAMES.items()]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @group.command(name="set", description="Choose a Discord channel for parlays or model updates")
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.choices(kind=[app_commands.Choice(name=k, value=k) for k in ROUTE_NAMES])
    async def set_channel(interaction: discord.Interaction, kind: app_commands.Choice[str], channel: discord.TextChannel):
        if kind.value not in ROUTE_NAMES:
            await interaction.response.send_message("Choose one of the listed publication types.", ephemeral=True)
            return
        issue = channel_issue(interaction, channel)
        if issue:
            await interaction.response.send_message(issue, ephemeral=True)
            return
        posts.set_channel(interaction.guild_id, kind.value, channel.id)
        if kind.value == "parlay":
            await interaction.response.send_message(f"🏈 Weekly parlay boards will post in {channel.mention}. "
                                                    "See the latest with /parlay.", ephemeral=True)
            return
        if kind.value == "gas":
            await interaction.response.send_message(
                f"🔥 Natural gas picks, wins, losses, outs and gas news alerts (EIA storage, weather outlooks) "
                f"will post in {channel.mention}. Compare the models with /gas leaderboard.", ephemeral=True)
            return
        if kind.value == "oil":
            await interaction.response.send_message(
                f"🛢️ WTI crude picks, wins, losses, outs and oil news alerts will post in {channel.mention}. "
                "Compare the models with /oil leaderboard.", ephemeral=True)
            return
        if kind.value == "chief":
            await interaction.response.send_message(
                f"🎖️ Chief Beef Kirkey will track every bot in {channel.mention}: every new trade and result, "
                "alerts when a bot goes down or hits its loss limit, and status reports at 8 AM and 8 PM Arizona. "
                "Use /chiefkirkey status any time.", ephemeral=True)
            return
        if kind.value == "players":
            await interaction.response.send_message(f"Weekly player yardage picks will post in {channel.mention}. "
                                                    "Use /player-stats to check a forecast.", ephemeral=True)

    tree.add_command(group)
