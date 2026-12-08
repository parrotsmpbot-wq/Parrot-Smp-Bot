"""
Build Service.

The dashboard (Build Service page) sets: the panel channel, the ticket category (plus
overflow categories), the ping/allow/manager roles, the receiver IGN the money is paid to, the
server fee %, the price per block and whether payment verification is on.

What members see:
  a panel of builds + prices  ->  a private ticket  ->  a payment embed  ->  "Start Pay"
  ->  the bot follows the receiver in-game and confirms the payment  ->  a builder claims it
  ->  the build is delivered  ->  the customer confirms  ->  the builder is paid (price - fee).

What staff use:
  /builder ...  taking, delivering and checking builds
  /bm ...       running the service: panel, prices, quotes, refunds, payouts, force tools

Payment detection is NOT a balance check and NOT the public DonutSMP API: it is the same
mechanism Donut Network already runs (utils/pay_watch.py): the existing worker account follows
the receiver in-game and the bot reads the chat while it follows, so the payer, the receiver and
the amount are matched against the pending payment.

All command configuration (enable/disable, roles, prefix) stays on the dashboard's single
Commands page through @command_check(). This page only owns the *service* settings.

Collections: build_settings, builds, build_files (GridFS), build_tickets, build_panels,
builder_ledger, builder_profiles, pay_verifications, pay_log.
"""
import asyncio
import typing
from datetime import datetime, timezone

import discord
from discord.ext import commands, tasks

from utils.permissions import command_check
from utils.embeds import error_embed, base_embed, success_embed, info_embed
from utils.litematic import litematic_attachments
from utils import pay_watch as pw
from utils import pay_log as pl
from utils import build_core as bc
from utils.log import get_logger
from utils.hierarchy import is_guild_owner

logger = get_logger(__name__)


def _db(ctx_or_interaction):
    """The bot from either a Context or an Interaction."""
    bot = getattr(ctx_or_interaction, "client", None) or getattr(ctx_or_interaction, "bot", None)
    return getattr(bot, "db", None)


# ---------------------------------------------------------------------------
# persistent buttons (they survive restarts)
# ---------------------------------------------------------------------------

class StartPayButton(discord.ui.DynamicItem[discord.ui.Button],
                     template=r"build:pay:(?P<channel>\d+)"):
    """The customer starts the payment: IGN -> follow the receiver -> confirm automatically."""

    def __init__(self, channel_id: int):
        super().__init__(discord.ui.Button(
            label="Start Pay", emoji="💰", style=discord.ButtonStyle.success,
            custom_id=f"build:pay:{channel_id}"))
        self.channel_id = channel_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["channel"]))

    async def callback(self, interaction: discord.Interaction):
        await _start_pay(interaction, self.channel_id)


class CancelPayButton(discord.ui.DynamicItem[discord.ui.Button],
                      template=r"build:cancelpay:(?P<channel>\d+)"):
    """Cancel the payment watch (the customer or staff)."""

    def __init__(self, channel_id: int):
        super().__init__(discord.ui.Button(
            label="Cancel", emoji="✖️", style=discord.ButtonStyle.danger,
            custom_id=f"build:cancelpay:{channel_id}"))
        self.channel_id = channel_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["channel"]))

    async def callback(self, interaction: discord.Interaction):
        await _cancel_pay(interaction, self.channel_id)


class ConfirmDeliveryButton(discord.ui.DynamicItem[discord.ui.Button],
                             template=r"build:received:(?P<channel>\d+)"):
    """The customer confirms they got the build -> the builder can be paid."""

    def __init__(self, channel_id: int):
        super().__init__(discord.ui.Button(
            label="I received it", emoji="✅", style=discord.ButtonStyle.success,
            custom_id=f"build:received:{channel_id}"))
        self.channel_id = channel_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["channel"]))

    async def callback(self, interaction: discord.Interaction):
        await _confirm_delivery(interaction, self.channel_id)


class BuilderPaidButton(discord.ui.DynamicItem[discord.ui.Button],
                        template=r"build:builderpaid:(?P<channel>\d+)"):
    """Staff record that the builder was paid (payout ledger entry)."""

    def __init__(self, channel_id: int):
        super().__init__(discord.ui.Button(
            label="Mark builder paid", emoji="💵", style=discord.ButtonStyle.primary,
            custom_id=f"build:builderpaid:{channel_id}"))
        self.channel_id = channel_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["channel"]))

    async def callback(self, interaction: discord.Interaction):
        await _mark_builder_paid(interaction, self.channel_id)


class PanelSelect(discord.ui.DynamicItem[discord.ui.Select],
                  template=r"build:panel:(?P<guild>\d+)"):
    """Pick a build on the panel to open a private ticket."""

    def __init__(self, guild_id: int, builds: list):
        options = [discord.SelectOption(label=bc.option_label(b), value=str(b["_id"]))
                   for b in builds[:25]]
        if not options:
            options = [discord.SelectOption(label="No builds yet", value="none")]
        super().__init__(discord.ui.Select(
            placeholder="Choose a build", options=options, custom_id=f"build:panel:{guild_id}"))
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        guild_id = int(match["guild"])
        builds = await bc.active_builds(_db(interaction), guild_id)
        return cls(guild_id, builds)

    async def callback(self, interaction: discord.Interaction):
        if not self.values or self.values[0] == "none":
            await interaction.response.send_message("There are no builds to pick yet.", ephemeral=True)
            return
        await bc.open_ticket(interaction, self.values[0])


# ---------------------------------------------------------------------------
# the customer-facing flows (also used by the buttons above)
# ---------------------------------------------------------------------------

class IgnModal(discord.ui.Modal, title="Your Minecraft IGN"):
    ign = discord.ui.TextInput(label="Minecraft username", placeholder="e.g. Notch",
                               min_length=3, max_length=16)

    def __init__(self, channel_id: int):
        super().__init__()
        self.channel_id = channel_id

    async def on_submit(self, interaction: discord.Interaction):
        await _begin_pay(interaction, self.channel_id, str(self.ign.value).strip())


async def _start_pay(interaction: discord.Interaction, channel_id: int):
    db = _db(interaction)
    ticket = await bc.get_ticket(db, channel_id)
    if not ticket:
        await interaction.response.send_message("This isn't a build ticket.", ephemeral=True)
        return
    if ticket.get("payment_status") in ("paid", "watching"):
        await interaction.response.send_message("This ticket is already paid (or being paid).", ephemeral=True)
        return
    await interaction.response.send_modal(IgnModal(channel_id))


async def _begin_pay(interaction: discord.Interaction, channel_id: int, ign: str):
    await interaction.response.defer(ephemeral=True)
    db = _db(interaction)
    if not pw.fmt_ign_ok(ign):
        await interaction.followup.send("That doesn't look like a valid Minecraft username.", ephemeral=True)
        return
    ticket = await bc.get_ticket(db, channel_id)
    if not ticket:
        await interaction.followup.send("This isn't a build ticket.", ephemeral=True)
        return
    settings = await bc.settings(db, ticket["guild_id"])
    if not settings.get("verification", True):
        await bc.update_ticket(db, channel_id, player_ign=ign)
        await interaction.channel.send(embed=info_embed(
            f"Saved your IGN as **{ign}**. Payment verification is off on this server, so a "
            f"Build Manager will confirm your payment with `/bm force pay`."))
        await interaction.followup.send("Saved. A Build Manager will confirm your payment.", ephemeral=True)
        return
    receiver = (settings.get("receiver_ign") or "").strip()
    if not receiver:
        await interaction.followup.send("The server hasn't set the receiver IGN yet - tell a Build Manager.",
                                        ephemeral=True)
        return
    amount = int(ticket.get("amount_due") or ticket.get("price") or 0)
    if amount <= 0:
        await interaction.followup.send("This ticket has no price yet - tell a Build Manager.", ephemeral=True)
        return
    ok, err, watch = await pw.start_watch(
        interaction.client, guild_id=int(ticket["guild_id"]), kind="build", ref=str(channel_id),
        payer=ign, receiver=receiver, amount=amount,
        on_result=lambda w, outcome, ev: bc.payment_finished(interaction.client, w, outcome, ev),
        meta={"ticket": str(channel_id)})
    if not ok:
        msg = {"busy_receiver": f"**{receiver}** is already being watched for another payment. Try again shortly.",
               "too_many": "Too many payments are being watched right now. Try again shortly.",
               "not_configured": "Payment verification isn't set up on this bot (no worker).",
               }.get(err, pw.mc_worker.ERROR_HINTS.get(err, err))
        await interaction.followup.send(msg, ephemeral=True)
        return
    await bc.update_ticket(db, channel_id, payment_status="watching", player_ign=ign,
                            watch_started_at=datetime.now(timezone.utc))
    await pl.log(db, ticket["guild_id"], "watch", channel_id,
                  f"watching {receiver} for {pw.fmt_money(amount)} from {ign}")
    fresh = await bc.get_ticket(db, channel_id) or ticket
    kind, embed, view = bc.panel_payload(fresh, settings)     # Start disabled while watching
    await bc.post_panel(interaction.channel, db, fresh, kind or "pay",
                        embed or build_embed(fresh, settings), view)
    await interaction.followup.send(
        f"Watching **{receiver}** for **{pw.fmt_money(amount)}** from **{ign}** for 5 minutes. "
        f"Pay in-game with `/pay {receiver} {amount}` and I'll confirm it here automatically.",
        ephemeral=True)


async def _cancel_pay(interaction: discord.Interaction, channel_id: int):
    db = _db(interaction)
    ticket = await bc.get_ticket(db, channel_id)
    if not ticket:
        await interaction.response.send_message("This isn't a build ticket.", ephemeral=True)
        return
    watch = pw.WATCHES.get((ticket.get("player_ign") or "").lower().lstrip("."))
    if watch is None:
        await interaction.response.send_message("No payment is being watched here.", ephemeral=True)
        return
    if interaction.user.id != int(ticket.get("opener_id") or 0) \
            and not await bc.is_manager(interaction, ticket["guild_id"]):
        await interaction.response.send_message("Only the customer or a Build Manager can cancel.", ephemeral=True)
        return
    watch.cancel_now()
    await bc.update_ticket(db, channel_id, payment_status="pending")
    await interaction.response.send_message("Cancelled the payment watch.", ephemeral=True)


async def _confirm_delivery(interaction: discord.Interaction, channel_id: int):
    db = _db(interaction)
    ticket = await bc.get_ticket(db, channel_id)
    if not ticket:
        await interaction.response.send_message("This isn't a build ticket.", ephemeral=True)
        return
    if interaction.user.id != int(ticket.get("opener_id") or 0):
        await interaction.response.send_message("Only the customer can confirm the delivery.", ephemeral=True)
        return
    if ticket.get("status") != "delivered":
        await interaction.response.send_message("The build hasn't been delivered yet.", ephemeral=True)
        return
    await bc.confirm_delivery(interaction.client, channel_id)
    await interaction.response.send_message("Thanks! A Build Manager will pay the builder.", ephemeral=True)


async def _mark_builder_paid(interaction: discord.Interaction, channel_id: int):
    db = _db(interaction)
    ticket = await bc.get_ticket(db, channel_id)
    if not ticket:
        await interaction.response.send_message("This isn't a build ticket.", ephemeral=True)
        return
    if not await bc.is_manager(interaction, ticket["guild_id"]):
        await interaction.response.send_message("Only a Build Manager can do that.", ephemeral=True)
        return
    amount = await bc.pay_builder(db, ticket)
    await interaction.response.send_message(
        f"Recorded the builder payout of **{pw.fmt_money(amount)}**.", ephemeral=True)


def build_embed(ticket: dict, settings: dict) -> discord.Embed:
    price = int(ticket.get("amount_due") or ticket.get("price") or 0)
    e = base_embed(title=f"🧱 Build ticket · {ticket.get('build_name') or 'Custom build'}",
                    color=0x5865F2,
                    description=ticket.get("quote_note") or "Pay below and a builder will start on it.")
    e.add_field(name="Price", value=f"**{pw.fmt_money(price)}**")
    e.add_field(name="Status", value=bc.status_label(ticket))
    if ticket.get("player_ign"):
        e.add_field(name="Your IGN", value=f"`{ticket['player_ign']}`")
    if settings.get("receiver_ign"):
        e.add_field(name="Pay to", value=f"`{settings['receiver_ign']}`")
    if ticket.get("builder_id"):
        e.add_field(name="Builder", value=f"<@{ticket['builder_id']}>")
    e.set_footer(text="Start Pay -> pay in-game -> the bot confirms it automatically.")
    return e


# ---------------------------------------------------------------------------
# the cog
# ---------------------------------------------------------------------------

class Builds(commands.Cog):
    @commands.hybrid_group(name="builder", description="Take and deliver builds",
                           invoke_without_command=True)
    async def builder(self, ctx: commands.Context):
        if ctx.invoked_subcommand is None:
            await ctx.send(embed=bc.help_embed("🧱 Builder commands", bc.BUILDER_HELP))

    @commands.hybrid_group(name="bm", description="Run the build service",
                           invoke_without_command=True)
    async def bm(self, ctx: commands.Context):
        if ctx.invoked_subcommand is None:
            await ctx.send(embed=bc.help_embed("🛠️ Build Manager commands", bc.BM_HELP))

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_dynamic_items(StartPayButton, CancelPayButton,
                                    ConfirmDeliveryButton, BuilderPaidButton, PanelSelect)
        db = getattr(self.bot, "db", None)
        if db is None:
            logger.warning("builds: no database, cog still loads (commands will explain)")
            return
        if not self._repost_panels.is_running():
            self._repost_panels.start()
        try:
            await db["build_tickets"].create_index([("guild_id", 1), ("status", 1)])
            await db["builds"].create_index([("guild_id", 1), ("position", 1)])
            await db["pay_log"].create_index([("guild_id", 1), ("at", -1)])
            await db["builder_ledger"].create_index([("guild_id", 1), ("builder_id", 1)])
        except Exception as e:
            logger.warning(f"builds: index failed: {e}")

    async def cog_unload(self):
        self._repost_panels.cancel()

    # ── keep the payment panels at the bottom of the ticket ────────────────────
    @tasks.loop(minutes=5)
    async def _repost_panels(self):
        """Every 5 minutes: when someone chatted under a live quote / pay-watch / payout
        panel, send it again at the bottom (same buttons) and remove the old copy."""
        db = getattr(self.bot, "db", None)
        if db is None:
            return
        query = {"panel_msg_id": {"$ne": None}, "status": {"$ne": "closed"},
                 "builder_paid": {"$ne": True}}
        async for ticket in db["build_tickets"].find(query):
            try:
                await self._repost_one(db, ticket)
            except Exception as e:                   # one broken ticket must not stop the rest
                logger.warning(f"builds: panel repost failed for {ticket.get('_id')}: {e}")

    @_repost_panels.before_loop
    async def _before_repost_panels(self):
        await self.bot.wait_until_ready()

    async def _repost_one(self, db, ticket: dict):
        channel = self.bot.get_channel(int(ticket["_id"]))
        if channel is None:
            return
        kind = bc.active_panel_kind(ticket)
        if kind is None or kind != ticket.get("panel_kind"):
            return                                   # not live any more (paid, closed, ...)
        last = getattr(channel, "last_message_id", None)
        if not last or str(last) == str(ticket.get("panel_msg_id")):
            return                                   # nobody chatted: panel is already last
        age = datetime.now(timezone.utc) - discord.utils.snowflake_time(int(ticket["panel_msg_id"]))
        if age.total_seconds() < 300:
            return                                   # posted less than 5 minutes ago
        s = await bc.settings(db, ticket["guild_id"])
        kind, embed, view = bc.panel_payload(ticket, s)
        if kind:
            await bc.post_panel(channel, db, ticket, kind, embed, view)

    # ── helpers shared by the commands ─────────────────────────────────────────
    async def _ticket(self, ctx) -> typing.Optional[dict]:
        """The ticket of the channel the command runs in (None when it isn't a ticket)."""
        db = getattr(self.bot, "db", None)
        if db is None or ctx.guild is None:
            return None
        return await bc.get_ticket(db, ctx.channel.id)

    async def _manager(self, ctx) -> bool:
        if not isinstance(ctx.author, discord.Member):
            return False
        return await bc.is_manager(ctx, ctx.author.guild.id)

    async def _builder_may(self, ctx, ticket: dict) -> bool:
        """The assigned builder, a manager, or (when unclaimed) any builder-role member."""
        if await self._manager(ctx):
            return True
        if ticket.get("builder_id"):
            return str(ctx.author.id) == str(ticket["builder_id"])
        db = getattr(self.bot, "db", None)
        settings = await bc.settings(db, ticket["guild_id"])
        role_id = (settings.get("manager_role_id") or "")
        allow = [str(r) for r in (settings.get("allow_role_ids") or [])]
        member_roles = {str(r.id) for r in getattr(ctx.author, "roles", [])}
        return bool(member_roles & set(allow)) or (bool(role_id) and role_id in member_roles) \
            or is_guild_owner(ctx.author)

    # ══════════════════════════════════════════════════════════════════════════
    # BUILDER
    # ══════════════════════════════════════════════════════════════════════════
    @builder.command(name="claim", description="Claim a build ticket")
    @command_check()
    async def builder_claim(self, ctx: commands.Context, ticket: typing.Optional[str] = None):
        db = getattr(self.bot, "db", None)
        if db is None or ctx.guild is None:
            await ctx.send(embed=error_embed("The build service isn't set up yet."))
            return
        doc = await self._ticket(ctx)
        if doc is None and ticket:
            clean = "".join(ch for ch in ticket if ch.isdigit())
            doc = await bc.get_ticket(db, int(clean)) if clean else None
        if doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket, or give the ticket's channel ID."))
            return
        if doc.get("status") not in ("open", "claimed"):
            await ctx.send(embed=error_embed("That ticket is already closed."))
            return
        if doc.get("builder_id") and str(doc["builder_id"]) != str(ctx.author.id):
            await ctx.send(embed=error_embed(f"It's already claimed by <@{doc['builder_id']}>."))
            return
        if doc.get("payment_status") != "paid":
            await ctx.send(embed=error_embed(
                "This build hasn't been paid yet. Wait for the payment to be confirmed, or ask a "
                "Build Manager to force it."))
            return
        ign = await bc.builder_ign(db, ctx.author.id)
        await bc.update_ticket(db, doc["_id"], builder_id=str(ctx.author.id), builder_name=ctx.author.display_name,
                                builder_ign=ign or None, status="claimed",
                                claimed_at=datetime.now(timezone.utc))
        await ctx.send(embed=success_embed(
            f"<@{ctx.author.id}> claimed this build"
            + (f" (IGN `{ign}`)" if ign else " - set your payout IGN with `/builder ign set`") + "."))

    @builder.command(name="unclaim", description="Give a build ticket back")
    @command_check()
    async def builder_unclaim(self, ctx: commands.Context):
        doc = await self._ticket(ctx)
        if doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket."))
            return
        if not await self._builder_may(ctx, doc):
            await ctx.send(embed=error_embed("You don't have this ticket."))
            return
        await bc.update_ticket(getattr(self.bot, "db", None), doc["_id"], builder_id=None,
                                builder_ign=None, status="open", claimed_at=None)
        await ctx.send(embed=success_embed("This build is back in the queue."))

    @builder.command(name="finish", description="Mark the build as delivered (attach the build file here)")
    @command_check()
    async def builder_finish(self, ctx: commands.Context):
        doc = await self._ticket(ctx)
        if doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket."))
            return
        if not await self._builder_may(ctx, doc):
            await ctx.send(embed=error_embed("You don't have this ticket."))
            return
        db = getattr(self.bot, "db", None)
        files = litematic_attachments(ctx.message) if ctx.message else []
        file_id = file_id_name = None
        if files:
            data = await files[0].read()
            file_id, file_id_name = await bc.store_build_file(db, doc, data, files[0].filename)
        await bc.update_ticket(db, doc["_id"], status="delivered", delivered_at=datetime.now(timezone.utc),
                                file_id=file_id, filename=file_id_name or doc.get("filename"),
                                needs_file=False if files else doc.get("needs_file", True))
        await pl.log(db, doc["guild_id"], "delivered", doc["_id"],
                      f"<@{ctx.author.id}> delivered {doc.get('build_name') or 'the build'}")
        view = discord.ui.View(timeout=None)
        view.add_item(ConfirmDeliveryButton(int(doc["_id"])))
        await ctx.send(embed=success_embed(
            "Marked as delivered. The customer confirms with the button below."),
            view=view)

    @builder.command(name="info", description="Show this ticket's details")
    @command_check()
    async def builder_info(self, ctx: commands.Context):
        db = getattr(self.bot, "db", None)
        doc = await self._ticket(ctx)
        if doc is None or db is None:
            await ctx.send(embed=error_embed("Run this in a build ticket."))
            return
        settings = await bc.settings(db, doc["guild_id"])
        await ctx.send(embed=build_embed(doc, settings))

    @builder.command(name="rename", description="Rename this build ticket")
    @command_check()
    async def builder_rename(self, ctx: commands.Context, name: str):
        doc = await self._ticket(ctx)
        if doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket."))
            return
        if not await self._builder_may(ctx, doc):
            await ctx.send(embed=error_embed("You don't have this ticket."))
            return
        await bc.update_ticket(getattr(self.bot, "db", None), doc["_id"], build_name=name[:100])
        await ctx.send(embed=success_embed(f"Renamed this ticket to **{name[:100]}**."))

    @builder.command(name="close", description="Close this build ticket")
    @command_check()
    async def builder_close(self, ctx: commands.Context):
        doc = await self._ticket(ctx)
        if doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket."))
            return
        if not await self._builder_may(ctx, doc):
            await ctx.send(embed=error_embed("You don't have this ticket."))
            return
        await ctx.send(embed=success_embed("Closing this ticket in 5 seconds…"))
        await bc.close_ticket(self.bot, doc, by=ctx.author)
        await asyncio.sleep(5)
        try:
            await ctx.channel.delete(reason=f"Build ticket closed by {ctx.author}")
        except discord.HTTPException as e:
            logger.warning(f"builds: couldn't delete the ticket channel: {e}")

    @builder.command(name="stats", description="Builder statistics (payouts and delivered builds)")
    @command_check()
    async def builder_stats(self, ctx: commands.Context,
                             builder: typing.Optional[discord.Member] = None):
        db = getattr(self.bot, "db", None)
        if db is None or ctx.guild is None:
            await ctx.send(embed=error_embed("The build service isn't set up yet."))
            return
        target = builder or ctx.author
        rows = await bc.builder_stats(db, ctx.guild.id, target.id)
        e = base_embed(title=f"📊 Builder stats · {target.display_name}", color=0x5865F2,
                        description=bc.stats_text(rows))
        await ctx.send(embed=e, allowed_mentions=discord.AllowedMentions.none())

    @builder.command(name="file", description="Post the build file of this ticket")
    @command_check()
    async def builder_file(self, ctx: commands.Context):
        db = getattr(self.bot, "db", None)
        doc = await self._ticket(ctx)
        if doc is None or db is None:
            await ctx.send(embed=error_embed("Run this in a build ticket."))
            return
        f = await bc.load_build_file(db, doc)
        if f is None:
            await ctx.send(embed=error_embed("There's no build file on this ticket yet."))
            return
        await ctx.send(content="Here's the build file:", file=f)

    @builder.command(name="queue", description="Builds waiting to be taken")
    @command_check()
    async def builder_queue(self, ctx: commands.Context):
        db = getattr(self.bot, "db", None)
        if db is None or ctx.guild is None:
            await ctx.send(embed=error_embed("The build service isn't set up yet."))
            return
        rows = await bc.queue(db, ctx.guild.id)
        e = base_embed(title="🧱 Build queue", color=0x5865F2, description=bc.queue_text(rows))
        await ctx.send(embed=e)

    @builder.group(name="ign", description="Set or change your payout IGN",
                   invoke_without_command=True)
    async def builder_ign(self, ctx: commands.Context):
        db = getattr(self.bot, "db", None)
        current = await bc.builder_ign(db, ctx.author.id) if db and ctx.guild else None
        await ctx.send(embed=info_embed(
            f"Your payout IGN is **{current}**." if current else
            "You haven't set a payout IGN yet. Use `/builder ign set ign:<name>`."))

    @builder_ign.command(name="set", description="Save your payout IGN")
    @command_check()
    async def builder_ign_set(self, ctx: commands.Context, ign: str):
        await self._save_own_ign(ctx, ign)

    @builder_ign.command(name="change", description="Change your payout IGN")
    @command_check()
    async def builder_ign_change(self, ctx: commands.Context, ign: str):
        await self._save_own_ign(ctx, ign)

    async def _save_own_ign(self, ctx: commands.Context, ign: str):
        db = getattr(self.bot, "db", None)
        if db is None or ctx.guild is None:
            await ctx.send(embed=error_embed("The build service isn't set up yet."))
            return
        if not pw.fmt_ign_ok(ign):
            await ctx.send(embed=error_embed("That doesn't look like a valid Minecraft username."))
            return
        await bc.set_builder_ign(db, ctx.guild.id, ctx.author.id, ign)
        await ctx.send(embed=success_embed(f"Your payout IGN is now **{ign}**."))

    @builder.command(name="ticket-ign", description="Fix the customer's IGN on this ticket")
    @command_check()
    async def builder_ticket_ign(self, ctx: commands.Context, ign: str):
        doc = await self._ticket(ctx)
        if doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket."))
            return
        if not await self._builder_may(ctx, doc):
            await ctx.send(embed=error_embed("You don't have this ticket."))
            return
        if not pw.fmt_ign_ok(ign):
            await ctx.send(embed=error_embed("That doesn't look like a valid Minecraft username."))
            return
        await bc.update_ticket(getattr(self.bot, "db", None), doc["_id"], player_ign=ign)
        await ctx.send(embed=success_embed(f"The customer's IGN on this ticket is now **{ign}**."))

    @commands.hybrid_command(name="bhelp", description="What builders can do")
    @command_check()
    async def bhelp(self, ctx: commands.Context):
        await ctx.send(embed=bc.help_embed("🧱 Builder commands", bc.BUILDER_HELP))

    # ══════════════════════════════════════════════════════════════════════════
    # BUILD MANAGER
    # ══════════════════════════════════════════════════════════════════════════
    @bm.command(name="panel", description="Post the build panel (builds + prices)")
    @command_check()
    async def bm_panel(self, ctx: commands.Context,
                        channel: typing.Optional[discord.TextChannel] = None):
        db = getattr(self.bot, "db", None)
        if not await self._manager(ctx) or db is None:
            await ctx.send(embed=error_embed("Only a Build Manager can post the panel."))
            return
        target = channel or ctx.channel
        builds = await bc.active_builds(db, ctx.guild.id)
        settings = await bc.settings(db, ctx.guild.id) if hasattr(bc, "settings") else {}
        e = bc.panel_embed(builds, settings)
        view = discord.ui.View(timeout=None)
        view.add_item(PanelSelect(ctx.guild.id, builds))
        msg = await target.send(embed=e, view=view)
        await bc.save_panel(db, ctx.guild.id, target.id, msg.id)
        await ctx.send(embed=success_embed(f"Posted the panel in {target.mention}."))

    @bm.command(name="recap", description="Build service recap")
    @command_check()
    async def bm_recap(self, ctx: commands.Context, period: typing.Optional[str] = "today"):
        db = getattr(self.bot, "db", None)
        if not await self._manager(ctx) or db is None:
            await ctx.send(embed=error_embed("Only a Build Manager can do that."))
            return
        period = (period or "today").lower()
        rows = await bc.recap(db, ctx.guild.id, period)
        await ctx.send(embed=base_embed(title=f"📋 Build recap · {period}", color=0x5865F2,
                                         description=bc.recap_text(rows)))

    @bm.command(name="assign", description="Assign a builder to this ticket")
    @command_check()
    async def bm_assign(self, ctx: commands.Context, member: discord.Member):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        db = getattr(self.bot, "db", None)
        ign = await bc.builder_ign(db, member.id)
        await bc.update_ticket(db, doc["_id"], builder_id=str(member.id),
                                builder_name=member.display_name, builder_ign=ign or doc.get("builder_ign"),
                                status="claimed", claimed_at=datetime.now(timezone.utc))
        await ctx.send(embed=success_embed(f"{member.mention} is now the builder on this ticket."))

    @bm.command(name="unassign", description="Remove the builder from this ticket")
    @command_check()
    async def bm_unassign(self, ctx: commands.Context):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        await bc.update_ticket(getattr(self.bot, "db", None), doc["_id"], builder_id=None,
                                builder_ign=None, status="open", claimed_at=None)
        await ctx.send(embed=success_embed("The builder was removed; the ticket is back in the queue."))

    @bm.command(name="cancel-pay", description="Cancel the pending payment watch")
    @command_check()
    async def bm_cancel_pay(self, ctx: commands.Context):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        key = (doc.get("player_ign") or "").lower().lstrip(".")
        watch = pw.WATCHES.get(key) if key else None
        if watch is None:
            await ctx.send(embed=error_embed("No payment is being watched on this ticket."))
            return
        watch.cancel_now()
        await bc.update_ticket(getattr(self.bot, "db", None), doc["_id"], payment_status="pending")
        await ctx.send(embed=success_embed("Cancelled the payment watch."))

    @bm.command(name="reset-quote", description="Clear this ticket's quote")
    @command_check()
    async def bm_reset_quote(self, ctx: commands.Context):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        await bc.update_ticket(getattr(self.bot, "db", None), doc["_id"], quote=None,
                                quote_note=None, amount_due=doc.get("price"))
        await ctx.send(embed=success_embed("Quote cleared; the ticket is back to the build price."))

    @bm.command(name="repost-quote", description="Post this ticket's quote again")
    @command_check()
    async def bm_repost_quote(self, ctx: commands.Context):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        db = getattr(self.bot, "db", None)
        settings = await bc.settings(db, doc["guild_id"])
        kind, embed, view = bc.panel_payload(doc, settings)
        if kind is None:
            await ctx.send(embed=build_embed(doc, settings))
            return
        await bc.post_panel(ctx.channel, db, doc, kind, embed, view)

    @bm.command(name="skip-file", description="This ticket doesn't need a build file")
    @command_check()
    async def bm_skip_file(self, ctx: commands.Context):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        await bc.update_ticket(getattr(self.bot, "db", None), doc["_id"], needs_file=False)
        await ctx.send(embed=success_embed("This ticket no longer requires a build file."))

    # ── prices ───────────────────────────────────────────────────────────────
    @bm.group(name="price", description="Change this ticket's price",
              invoke_without_command=True)
    async def bm_price(self, ctx: commands.Context):
        doc = await self._ticket(ctx)
        if doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket."))
            return
        await ctx.send(embed=info_embed(
            f"This ticket's price is **{pw.fmt_money(doc.get('amount_due') or doc.get('price'))}** "
            f"(build price {pw.fmt_money(doc.get('price'))})."))

    async def _price_change(self, ctx: commands.Context, how: str, amount: str = None):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        db = getattr(self.bot, "db", None)
        current = int(doc.get("amount_due") or doc.get("price") or 0)
        if how == "cancel":
            await bc.update_ticket(db, doc["_id"], amount_due=doc.get("price"), quote=None)
            await ctx.send(embed=success_embed("Price reset to the build price."))
            return
        value = pw.parse_amount(amount) if amount else None
        if value is None:
            await ctx.send(embed=error_embed("Give an amount, like `250k` or `1.5m`."))
            return
        if how == "set":
            new = value
        elif how == "more":
            new = current + value
        elif how == "less":
            new = max(1, current - value)
        else:                                   # force
            new = value
        await bc.update_ticket(db, doc["_id"], amount_due=int(new), quote=int(new),
                               quote_note=doc.get("quote_note"))
        await pl.log(db, doc["guild_id"], "price", doc["_id"],
                     f"{ctx.author} set the price to {pw.fmt_money(new)} ({how})")
        await ctx.send(embed=success_embed(f"This ticket's price is now **{pw.fmt_money(new)}**."))

    @bm_price.command(name="set", description="Set this ticket's price")
    @command_check()
    async def bm_price_set(self, ctx: commands.Context, amount: str):
        await self._price_change(ctx, "set", amount)

    @bm_price.command(name="more", description="Add to this ticket's price")
    @command_check()
    async def bm_price_more(self, ctx: commands.Context, amount: str):
        await self._price_change(ctx, "more", amount)

    @bm_price.command(name="less", description="Take from this ticket's price")
    @command_check()
    async def bm_price_less(self, ctx: commands.Context, amount: str):
        await self._price_change(ctx, "less", amount)

    @bm_price.command(name="cancel", description="Go back to the build price")
    @command_check()
    async def bm_price_cancel(self, ctx: commands.Context):
        await self._price_change(ctx, "cancel")

    @bm_price.command(name="force", description="Force this ticket's price")
    @command_check()
    async def bm_price_force(self, ctx: commands.Context, amount: str):
        await self._price_change(ctx, "force", amount)

    # ── refunds ─────────────────────────────────────────────────────────────
    @bm.group(name="refund", description="Refund the customer", invoke_without_command=True)
    async def bm_refund(self, ctx: commands.Context):
        doc = await self._ticket(ctx)
        if doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket."))
            return
        await ctx.send(embed=info_embed(
            f"Refund state: **{doc.get('refund_status') or 'none'}**"
            + (f" ({doc.get('refund_percent')}% = {pw.fmt_money(doc.get('refund_amount'))})"
               if doc.get("refund_percent") else "")))

    async def _refund(self, ctx: commands.Context, how: str, percentage: int = None):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        db = getattr(self.bot, "db", None)
        if how == "cancel":
            await bc.update_ticket(db, doc["_id"], refund_percent=None, refund_status=None)
            await ctx.send(embed=success_embed("Refund cancelled."))
            return
        pct = 100 if percentage is None else max(1, min(100, int(percentage)))
        amount = int(int(doc.get("amount_due") or doc.get("price") or 0) * pct / 100)
        await bc.update_ticket(db, doc["_id"], refund_percent=pct,
                               refund_status="forced" if how == "force" else "pending",
                               refund_amount=amount)
        await pl.log(db, doc["guild_id"], "refund", doc["_id"],
                     f"{ctx.author} started a {pct}% refund ({pw.fmt_money(amount)})")
        await ctx.send(embed=info_embed(
            f"Refund of **{pw.fmt_money(amount)}** ({pct}%) recorded. Pay the customer "
            f"and confirm it with `/bm force owner-paid` once it is sent."))

    @bm_refund.command(name="start", description="Start a refund (percentage optional)")
    @command_check()
    async def bm_refund_start(self, ctx: commands.Context, percentage: int = None):
        await self._refund(ctx, "start", percentage)

    @bm_refund.command(name="cancel", description="Cancel the refund on this ticket")
    @command_check()
    async def bm_refund_cancel(self, ctx: commands.Context):
        await self._refund(ctx, "cancel")

    @bm_refund.command(name="force", description="Force a refund (logged)")
    @command_check()
    async def bm_refund_force(self, ctx: commands.Context, percentage: int = None):
        await self._refund(ctx, "force", percentage)

    # ── force tools ─────────────────────────────────────────────────────────
    @bm.group(name="force", description="Force a payment / delivery / payout state",
              invoke_without_command=True)
    async def bm_force(self, ctx: commands.Context):
        await ctx.send(embed=info_embed(
            "Use `pay`, `unpay`, `finish`, `builder-paid` or `owner-paid`. Every force action is logged."))

    async def _force(self, ctx: commands.Context, act: str, amount: str = None,
                     second_owner: discord.Member = None):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        db = getattr(self.bot, "db", None)
        value = pw.parse_amount(amount) if amount else None
        who = f" by {ctx.author}"
        if act == "pay":
            await bc.update_ticket(
                db, doc["_id"], payment_status="paid", paid_at=datetime.now(timezone.utc),
                amount_due=int(value or doc.get("amount_due") or doc.get("price") or 0),
                second_owner_id=str(second_owner.id) if second_owner else doc.get("second_owner_id"))
            await pl.log(db, doc["guild_id"], "force-pay", doc["_id"], f"forced pay{who}")
            return await ctx.send(embed=success_embed("Payment marked as received (forced)."))
        if act == "unpay":
            await bc.update_ticket(db, doc["_id"], payment_status="pending", paid_at=None)
            await pl.log(db, doc["guild_id"], "force-unpay", doc["_id"], f"forced unpay{who}")
            return await ctx.send(embed=success_embed("Payment marked as unpaid (forced)."))
        if act == "finish":
            await bc.update_ticket(db, doc["_id"], status="delivered",
                                   delivered_at=datetime.now(timezone.utc))
            await pl.log(db, doc["guild_id"], "force-finish", doc["_id"], f"forced finish{who}")
            return await ctx.send(embed=success_embed("Marked as delivered (forced)."))
        target = int(value or doc.get("amount_due") or doc.get("price") or 0)
        if act == "builder-paid" and value is None and doc.get("payout_override") is not None:
            target = max(0, int(doc["payout_override"]))      # the payout a manager set
        await bc.ledger_add(db, doc["guild_id"], doc.get("builder_id") or "0",
                            "payout" if act == "builder-paid" else "refund", target,
                            doc["_id"], f"forced {act}{who}")
        if act == "builder-paid":
            await bc.update_ticket(db, doc["_id"], builder_paid=True, status="closed",
                                   payout=target, closed_at=datetime.now(timezone.utc))
        else:
            await bc.update_ticket(db, doc["_id"], refund_status="paid", status="closed",
                                   closed_at=datetime.now(timezone.utc))
        await pl.log(db, doc["guild_id"], act, doc["_id"], f"{pw.fmt_money(target)}{who}")
        await ctx.send(embed=success_embed(
            f"Recorded a {'builder payout' if act == 'builder-paid' else 'refund'} of "
            f"**{pw.fmt_money(target)}**."))

    @bm_force.command(name="pay", description="Staff-confirm a payment")
    @command_check()
    async def bm_force_pay(self, ctx: commands.Context, amount: str = None,
                           second_owner: discord.Member = None):
        await self._force(ctx, "pay", amount, second_owner)

    @bm_force.command(name="unpay", description="Mark a payment unpaid")
    @command_check()
    async def bm_force_unpay(self, ctx: commands.Context):
        await self._force(ctx, "unpay")

    @bm_force.command(name="finish", description="Mark the build delivered")
    @command_check()
    async def bm_force_finish(self, ctx: commands.Context):
        await self._force(ctx, "finish")

    @bm_force.command(name="builder-paid", description="Record the builder payout")
    @command_check()
    async def bm_force_builder_paid(self, ctx: commands.Context, amount: str = None):
        await self._force(ctx, "builder-paid", amount)

    @bm_force.command(name="owner-paid", description="Record a refund paid to the customer")
    @command_check()
    async def bm_force_owner_paid(self, ctx: commands.Context, amount: str = None,
                                  second_owner: discord.Member = None):
        await self._force(ctx, "owner-paid", amount, second_owner)

    # ── accounts ────────────────────────────────────────────────────────────
    @bm.group(name="ign", description="Set or remove a builder's payout IGN",
              invoke_without_command=True)
    async def bm_ign(self, ctx: commands.Context):
        await ctx.send(embed=info_embed("Use `/bm ign set` or `/bm ign remove`."))

    @bm_ign.command(name="set", description="Save a builder's payout IGN")
    @command_check()
    async def bm_ign_set(self, ctx: commands.Context, builder: discord.Member, ign: str):
        if not await self._manager(ctx):
            await ctx.send(embed=error_embed("Only a Build Manager can do that."))
            return
        if not pw.fmt_ign_ok(ign):
            await ctx.send(embed=error_embed("Give a valid Minecraft username."))
            return
        db = getattr(self.bot, "db", None)
        await bc.set_builder_ign(db, ctx.guild.id, builder.id, ign, by=str(ctx.author.id))
        await ctx.send(embed=success_embed(f"{builder.mention}'s payout IGN is **{ign}**."))

    @bm_ign.command(name="remove", description="Remove a builder's payout IGN")
    @command_check()
    async def bm_ign_remove(self, ctx: commands.Context, builder: discord.Member):
        if not await self._manager(ctx):
            await ctx.send(embed=error_embed("Only a Build Manager can do that."))
            return
        db = getattr(self.bot, "db", None)
        await bc.set_builder_ign(db, ctx.guild.id, builder.id, None, by=str(ctx.author.id))
        await ctx.send(embed=success_embed(f"Removed {builder.mention}'s payout IGN."))

    # ── tickets ────────────────────────────────────────────────────────────
    @bm.group(name="ticket", description="Manage who is in this ticket",
              invoke_without_command=True)
    async def bm_ticket(self, ctx: commands.Context):
        await ctx.send(embed=info_embed("Use `/bm ticket add`, `/bm ticket remove` or `/bm ticket force-close`."))

    @bm_ticket.command(name="add", description="Add a member to this ticket")
    @command_check()
    async def bm_ticket_add(self, ctx: commands.Context, member: discord.Member):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        try:
            await ctx.channel.set_permissions(member, view_channel=True, send_messages=True,
                                              read_message_history=True)
        except discord.HTTPException as e:
            await ctx.send(embed=error_embed(f"Couldn't add them: {e}"))
            return
        await ctx.send(embed=success_embed(f"Added {member.mention} to the ticket."))

    @bm_ticket.command(name="remove", description="Remove a member from this ticket")
    @command_check()
    async def bm_ticket_remove(self, ctx: commands.Context, member: discord.Member):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        try:
            await ctx.channel.set_permissions(member, overwrite=None)
        except discord.HTTPException as e:
            await ctx.send(embed=error_embed(f"Couldn't remove them: {e}"))
            return
        await ctx.send(embed=success_embed(f"Removed {member.mention} from the ticket."))

    @bm_ticket.command(name="force-close", description="Close and delete this ticket now")
    @command_check()
    async def bm_ticket_force_close(self, ctx: commands.Context):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        await bc.close_ticket(self.bot, doc, by=ctx.author, forced=True)
        await ctx.send(embed=success_embed("Ticket force-closed; deleting the channel in 5 seconds…"))
        await asyncio.sleep(5)
        try:
            await ctx.channel.delete(reason=f"Build ticket force-closed by {ctx.author}")
        except discord.HTTPException as e:
            logger.warning(f"builds: couldn't delete the ticket channel: {e}")

    # ── quotes & payouts ───────────────────────────────────────────────────
    @bm.group(name="quote", description="Quote a custom build price", invoke_without_command=True)
    async def bm_quote(self, ctx: commands.Context):
        doc = await self._ticket(ctx)
        if doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket."))
            return
        await ctx.send(embed=info_embed(
            f"Quote: **{pw.fmt_money(doc.get('quote'))}**" if doc.get("quote") else "No quote on this ticket yet."))

    @bm_quote.command(name="add", description="Quote a price for this custom build")
    @command_check()
    async def bm_quote_add(self, ctx: commands.Context, amount: str, note: str = None):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        value = pw.parse_amount(amount)
        if value is None:
            await ctx.send(embed=error_embed("Give a price, like `2m`."))
            return
        db = getattr(self.bot, "db", None)
        await bc.update_ticket(db, doc["_id"], quote=int(value), amount_due=int(value),
                               quote_note=(note or "")[:500] or None)
        settings = await bc.settings(db, doc["guild_id"])
        fresh = await bc.get_ticket(db, doc["_id"])
        kind, embed, view = bc.panel_payload(fresh, settings)
        if kind is None:
            await ctx.send(embed=build_embed(fresh, settings))
            return
        await bc.post_panel(ctx.channel, db, fresh, kind, embed, view)

    @bm_quote.command(name="accept", description="Accept the quote on this ticket")
    @command_check()
    async def bm_quote_accept(self, ctx: commands.Context):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        if not doc.get("quote"):
            await ctx.send(embed=error_embed("There's no quote on this ticket yet."))
            return
        await bc.update_ticket(getattr(self.bot, "db", None), doc["_id"],
                               amount_due=int(doc["quote"]), quote_accepted=True)
        await ctx.send(embed=success_embed(f"Quote accepted: **{pw.fmt_money(doc['quote'])}**."))

    @bm.group(name="payout", description="Set the builder payout of this ticket",
              invoke_without_command=True)
    async def bm_payout(self, ctx: commands.Context):
        doc = await self._ticket(ctx)
        if doc is None:
            await ctx.send(embed=info_embed(
                "Use `/bm payout set|more|less|cancel amount:<value>` inside a build ticket."))
            return
        s = await bc.settings(getattr(self.bot, "db", None), doc["guild_id"])
        fee = bc.fee_percent(s)
        text = f"This ticket's builder payout is **{pw.fmt_money(bc.payout_amount(doc, fee))}**"
        text += " (set by a manager, no fee taken)." if doc.get("payout_override") is not None \
            else f" (price minus the {fee}% fee)."
        await ctx.send(embed=info_embed(text))

    async def _payout_change(self, ctx: commands.Context, how: str, amount: str = None):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        if doc.get("builder_paid"):
            await ctx.send(embed=error_embed("The builder was already paid on this ticket."))
            return
        db = getattr(self.bot, "db", None)
        s = await bc.settings(db, doc["guild_id"])
        fee = bc.fee_percent(s)
        normal = bc.normal_payout(doc, fee)
        if how == "cancel":
            await bc.update_ticket(db, doc["_id"], payout_override=None)
            await pl.log(db, doc["guild_id"], "payout-set", doc["_id"],
                         f"{ctx.author} went back to the normal payout {pw.fmt_money(normal)}")
            await ctx.send(embed=success_embed(
                f"Back to the normal payout: **{pw.fmt_money(normal)}** (price minus the {fee}% fee)."))
            return
        value = pw.parse_amount(amount) if amount else None
        if value is None:
            await ctx.send(embed=error_embed("Give an amount, like `80m` or `500k`."))
            return
        current = bc.payout_amount(doc, fee)
        if how == "more":
            new = current + int(value)
        elif how == "less":
            new = max(0, current - int(value))
        else:
            new = int(value)
        await bc.update_ticket(db, doc["_id"], payout_override=int(new))
        await pl.log(db, doc["guild_id"], "payout-set", doc["_id"],
                     f"{ctx.author} set the builder payout to {pw.fmt_money(new)} ({how}); "
                     f"normal was {pw.fmt_money(normal)}")
        diff = new - normal
        if diff < 0:
            note = f"The **{pw.fmt_money(-diff)}** difference is not paid to anyone."
        elif diff > 0:
            note = f"That is **{pw.fmt_money(diff)}** more than normal ({pw.fmt_money(normal)}); the extra comes from nowhere."
        else:
            note = "That is the same as the normal payout."
        await ctx.send(embed=success_embed(
            f"This ticket's builder payout is **{pw.fmt_money(new)}** (paid exactly, no fee on top). {note}"))
        fresh = await bc.get_ticket(db, doc["_id"])
        if bc.active_panel_kind(fresh) == "payout":      # keep the live payout panel correct
            kind, embed, view = bc.panel_payload(fresh, s)
            await bc.post_panel(ctx.channel, db, fresh, kind, embed, view)

    @bm_payout.command(name="set", description="Set the builder payout for this ticket")
    @command_check()
    async def bm_payout_set(self, ctx: commands.Context, amount: str):
        await self._payout_change(ctx, "set", amount)

    @bm_payout.command(name="more", description="Add to the builder payout of this ticket")
    @command_check()
    async def bm_payout_more(self, ctx: commands.Context, amount: str):
        await self._payout_change(ctx, "more", amount)

    @bm_payout.command(name="less", description="Take from the builder payout of this ticket")
    @command_check()
    async def bm_payout_less(self, ctx: commands.Context, amount: str):
        await self._payout_change(ctx, "less", amount)

    @bm_payout.command(name="cancel", description="Go back to the normal builder payout")
    @command_check()
    async def bm_payout_cancel(self, ctx: commands.Context):
        await self._payout_change(ctx, "cancel")

    # ── reviews (cosmetic; last) ───────────────────────────────────────────
    @bm.command(name="repost-review", description="Post the review request again")
    @command_check()
    async def bm_repost_review(self, ctx: commands.Context):
        doc = await self._ticket(ctx)
        if not await self._manager(ctx) or doc is None:
            await ctx.send(embed=error_embed("Run this in a build ticket (Build Managers only)."))
            return
        await ctx.send(embed=info_embed(
            "Thanks for buying a build! Please leave a vouch with `/vouches view`."))
        await bc.update_ticket(getattr(self.bot, "db", None), doc["_id"],
                                review_requested=True)

    @bm.command(name="backfill-reviews", description="List tickets that still need a review request")
    @command_check()
    async def bm_backfill_reviews(self, ctx: commands.Context):
        if not await self._manager(ctx) or ctx.guild is None:
            await ctx.send(embed=error_embed("Only a Build Manager can do that."))
            return
        db = getattr(self.bot, "db", None)
        rows = await bc.reviews_missing(db, ctx.guild.id)
        await ctx.send(embed=base_embed(title="Review requests to post", color=0x5865F2,
                                         description=bc.review_text(rows)))

    @commands.hybrid_command(name="bmhelp", description="What Build Managers can do")
    @command_check()
    async def bmhelp(self, ctx: commands.Context):
        await ctx.send(embed=bc.help_embed("🛠️ Build Manager commands", bc.BM_HELP))


async def setup(bot: commands.Bot):
    await bot.add_cog(Builds(bot))
