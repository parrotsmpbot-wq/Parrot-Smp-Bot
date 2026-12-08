"""
Build service data layer: everything the cog, the persistent buttons and the dashboard share.

Service settings (collection build_settings, one doc per server, written by the dashboard):
  panel_channel_id, panel_message_id, ticket_category_id, overflow_category_ids,
  ping_role_ids, allow_role_ids, manager_role_id, receiver_ign,
  fee_percent, price_per_block, verification (bool), log_channel_id,
  transcript_channel_id ("" = no transcripts are saved for build tickets)

Builds offered on the panel (collection builds, written by the dashboard):
  {_id, guild_id, name, price, description, footer, position, active}

Tickets (collection build_tickets, _id = the channel ID as a string):
  {_id, guild_id, kind "panel"|"custom"|"quote", status "open"|"claimed"|"delivered"|"closed",
   opener_id, player_ign, second_owner_id, builder_id, builder_name, builder_ign,
   build_id, build_name, price, amount_due, quote, quote_note, payout_override,
   payment_status "pending"|"watching"|"paid", refund_percent, refund_amount, refund_status,
   file_id, filename, needs_file, created_at, claimed_at, delivered_at, paid_at, closed_at,
   builder_paid, review_requested}

Ledger (collection builder_ledger): one row per payout / refund / adjustment, so
`/builder stats` and the dashboard can show what a builder earned and what was paid out.
"""
import asyncio
import io
from datetime import datetime, timedelta, timezone

import discord

from utils.embeds import base_embed, error_embed, success_embed, info_embed
from utils import pay_watch as pw
from utils import pay_log as pl
from utils.log import get_logger
from utils.hierarchy import is_guild_owner

logger = get_logger(__name__)

COLOR = 0x5865F2
STATUS_LABEL = {
    "open": "🟡 waiting for a builder",
    "claimed": "🔨 being built",
    "delivered": "📦 delivered - waiting for the customer",
    "closed": "🔒 closed",
}
PAY_LABEL = {"pending": "❌ not paid yet", "watching": "👀 watching the payment",
             "paid": "✅ paid"}

BUILDER_HELP = """
**Take a build**
`/builder claim [ticket]` - take the build in this ticket (or the one you name)
`/builder unclaim` - give it back to the queue
`/builder queue` - what's waiting to be taken (only paid builds)

**Deliver it**
`/builder finish` - attach the build file and mark it delivered
`/builder file` - post the build file again
`/builder rename name:<text>` - rename the ticket
`/builder info` - this ticket's details
`/builder close` - close the ticket when it's done

**Your account**
`/builder ign set ign:<name>` - your payout IGN (validated in-game)
`/builder ticket-ign ign:<name>` - fix the customer's IGN
`/builder stats [builder]` - how many builds you delivered and what you earned
"""

BM_HELP = """
**The panel**
`/bm panel [channel]` - post the build panel (builds + prices)

**Manage tickets**
`/bm assign member:<member>` / `/bm unassign` - give a build to a builder
`/bm cancel-pay` - stop watching a payment
`/bm reset-quote` / `/bm repost-quote` - quotes
`/bm skip-file` - this ticket needs no build file
`/bm ticket add|remove|force-close` - who's in the ticket, or close it
`/bm recap [period]` - today / week / month / all

**Prices**
`/bm price set|more|less|cancel|force amount:<value>` - change this ticket's price

**Money**
`/bm refund start [percentage]` / `/bm refund cancel` / `/bm refund force`
`/bm payout set|more|less|cancel amount:<value>` - the builder's payout on this ticket (the exact number is paid, no fee taken; any difference goes to nobody)
`/bm force pay [amount] [second_owner]` - staff-confirm a payment (logged)
`/bm force unpay` / `/bm force finish` / `/bm force builder-paid` / `/bm force owner-paid`

**Accounts**
`/bm ign set builder:<member> ign:<name>` / `/bm ign remove builder:<member>`

**Reviews** (cosmetic)
`/bm repost-review` / `/bm backfill-reviews`
"""


def _now():
    return datetime.now(timezone.utc)


def _money(n) -> str:
    try:
        return pw.fmt_money(int(n or 0))
    except (TypeError, ValueError):
        return "$0"


def help_embed(title: str, text: str) -> discord.Embed:
    return base_embed(title=title, color=COLOR, description=text.strip()[:4000])


# ---------------------------------------------------------------------------
# settings & builds
# ---------------------------------------------------------------------------

async def settings(db, guild_id) -> dict:
    if db is None:
        return {}
    return await db["build_settings"].find_one({"_id": str(guild_id)}) or {}


async def active_builds(db, guild_id) -> list:
    if db is None:
        return []
    rows = [b async for b in db["builds"].find({"guild_id": str(guild_id), "active": {"$ne": False}})]
    rows.sort(key=lambda b: (b.get("position") if isinstance(b.get("position"), int) else 10**6,
                             str(b.get("name") or "")))
    return rows


def option_label(build: dict) -> str:
    name = str(build.get("name") or "Build")[:80]
    price = _money(build.get("price"))
    label = f"{name} — {price}"
    return label[:100]


def panel_embed(builds: list, settings: dict | None = None) -> discord.Embed:
    """Build the panel embed. `settings` is the per-guild build_settings doc
    (optional). When panel_title / panel_image_url / panel_footer are set on
    it, they override the defaults; otherwise the original look is used."""
    settings = settings or {}
    if builds:
        rows = [f"**{b.get('name')}** — {_money(b.get('price'))}" for b in builds[:25]]
        description = "\n".join(rows)
    else:
        description = "No builds have been added yet - a Build Manager adds them on the dashboard."
    title = (settings.get("panel_title") or "🧱 Build Service").strip()[:200] or "🧱 Build Service"
    footer = (settings.get("panel_footer") or "Builds are paid in-game; the bot confirms the payment automatically.").strip()[:300]
    image_url = (settings.get("panel_image_url") or "").strip() or None
    e = base_embed(title=title, color=COLOR,
                    description=description + "\n\nPick a build below to open a private ticket.")
    e.set_footer(text=footer)
    if image_url:
        try:
            e.set_image(url=image_url)
        except Exception:
            pass
    return e


async def save_panel(db, guild_id, channel_id, message_id) -> None:
    await db["build_settings"].update_one(
        {"_id": str(guild_id)},
        {"$set": {"panel_channel_id": str(channel_id), "panel_message_id": str(message_id)}},
        upsert=True)


# ---------------------------------------------------------------------------
# tickets
# ---------------------------------------------------------------------------

async def get_ticket(db, channel_id) -> dict:
    if db is None:
        return None
    return await db["build_tickets"].find_one({"_id": str(channel_id)})


async def update_ticket(db, channel_id, **fields) -> None:
    if db is None or not fields:
        return
    await db["build_tickets"].update_one({"_id": str(channel_id)}, {"$set": fields})


def status_label(ticket: dict) -> str:
    status = STATUS_LABEL.get(ticket.get("status"), ticket.get("status") or "?")
    pay = PAY_LABEL.get(ticket.get("payment_status"), ticket.get("payment_status") or "")
    return f"{status}\n{pay}".strip()


async def is_manager(obj, guild_id) -> bool:
    """A Build Manager: the manager role, an allow role, or a server Administrator."""
    bot = getattr(obj, "client", None) or getattr(obj, "bot", None)
    db = getattr(bot, "db", None)
    member = getattr(obj, "author", None) or getattr(obj, "user", None)
    if member is None or db is None:
        return False
    guild = getattr(member, "guild", None)
    if guild is None or guild.id != int(guild_id):
        return False
    if is_guild_owner(member):
        return True
    s = await settings(db, guild_id)
    roles = {str(r.id) for r in getattr(member, "roles", [])}
    manager_role = str(s.get("manager_role_id") or "")
    allow = {str(r) for r in (s.get("allow_role_ids") or [])}
    return bool(roles & allow) or (bool(manager_role) and manager_role in roles)


async def open_ticket(interaction: discord.Interaction, build_id: str):
    """A customer picked a build on the panel: open their private ticket."""
    db = getattr(interaction.client, "db", None)
    s = await settings(db, interaction.guild_id)
    category_id = s.get("ticket_category_id")
    if not category_id:
        await interaction.response.send_message(
            "The server hasn't set the ticket category yet - tell a Build Manager.", ephemeral=True)
        return
    build = await db["builds"].find_one({"_id": str(build_id), "guild_id": str(interaction.guild_id)})
    if not build:
        await interaction.response.send_message("That build isn't available any more.", ephemeral=True)
        return
    # One open build ticket per customer per build, so a double click can't open two.
    existing = await db["build_tickets"].find_one({
        "guild_id": str(interaction.guild_id), "opener_id": str(interaction.user.id),
        "build_id": str(build_id), "status": {"$in": ["open", "claimed", "delivered"]}})
    if existing:
        await interaction.response.send_message(
            f"You already have an open ticket for this build: <#{existing['_id']}>", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    category = guild.get_channel(int(category_id))
    for extra in s.get("overflow_category_ids") or []:
        if category is not None and len(category.channels) >= 45:
            category = guild.get_channel(int(extra)) or category
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                      read_message_history=True, attach_files=True),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                              manage_channels=True, read_message_history=True),
    }
    manager_role = guild.get_role(int(s["manager_role_id"])) if s.get("manager_role_id") else None
    if manager_role:
        overwrites[manager_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                               read_message_history=True)
    try:
        channel = await guild.create_text_channel(
            name=f"build-{interaction.user.display_name}"[:95].lower(),
            category=category, overwrites=overwrites,
            topic=f"Build ticket for {interaction.user} · {build.get('name')}")
    except discord.HTTPException as e:
        await interaction.followup.send(f"I couldn't open the ticket: {e}", ephemeral=True)
        return
    from cogs.builds import build_embed, StartPayButton, CancelPayButton
    ticket = {
        "_id": str(channel.id), "guild_id": str(guild.id), "kind": "panel",
        "status": "open", "payment_status": "pending",
        "opener_id": str(interaction.user.id), "opener_name": interaction.user.display_name,
        "player_ign": None, "builder_id": None, "builder_name": None, "builder_ign": None,
        "build_id": str(build["_id"]), "build_name": build.get("name"),
        "price": int(build.get("price") or 0), "amount_due": int(build.get("price") or 0),
        "quote": None, "quote_note": None, "payout_override": None,
        "file_id": None, "filename": None, "needs_file": True,
        "created_at": _now(), "claimed_at": None, "delivered_at": None,
        "paid_at": None, "closed_at": None, "builder_paid": False,
    }
    await db["build_tickets"].insert_one(ticket)
    view = discord.ui.View(timeout=None)
    view.add_item(StartPayButton(channel.id))
    view.add_item(CancelPayButton(channel.id))
    try:
        await post_panel(channel, db, ticket, "pay", build_embed(ticket, s), view,
                         content=f"{interaction.user.mention}")
        ping = [f"<@&{r}>" for r in (s.get("ping_role_ids") or [])]
        if ping:
            await channel.send(content=" ".join(ping)[:1900],
                                allowed_mentions=discord.AllowedMentions(roles=True))
    except discord.HTTPException as e:
        logger.warning(f"builds: couldn't post in the new ticket: {e}")
    await interaction.followup.send(f"Your ticket is ready: {channel.mention}", ephemeral=True)


# ---------------------------------------------------------------------------
# builder payout + the three "payment panels" that get reposted
# ---------------------------------------------------------------------------

def fee_percent(s: dict) -> int:
    return max(0, min(100, int((s or {}).get("fee_percent") or 0)))


def normal_payout(ticket: dict, fee: int) -> int:
    """What the builder gets by default: the ticket's price minus the server fee."""
    amount = int(ticket.get("amount_due") or ticket.get("price") or 0)
    return int(amount * (100 - fee) / 100)


def payout_amount(ticket: dict, fee: int) -> int:
    """The builder payout. A manager-set payout is paid exactly (no fee on top); any
    difference to the normal payout is simply not paid to anyone."""
    override = ticket.get("payout_override")
    if override is not None:
        return max(0, int(override))
    return normal_payout(ticket, fee)


def active_panel_kind(ticket: dict):
    """Which payment panel is live right now: 'pay' (quote + pay/watch), 'payout', or None."""
    if ticket.get("status") == "closed" or ticket.get("builder_paid"):
        return None
    if ticket.get("status") == "delivered" and ticket.get("confirmed_at"):
        return "payout"
    if ticket.get("payment_status") in ("pending", "watching") and ticket.get("status") != "delivered":
        return "pay"
    return None


def panel_payload(ticket: dict, s: dict):
    """(kind, embed, view) for the ticket's live payment panel, or (None, None, None)."""
    from cogs.builds import build_embed, StartPayButton, CancelPayButton, BuilderPaidButton
    kind = active_panel_kind(ticket)
    channel_id = int(ticket["_id"])
    view = discord.ui.View(timeout=None)
    if kind == "pay":
        start = StartPayButton(channel_id)
        start.disabled = ticket.get("payment_status") == "watching"
        view.add_item(start)
        view.add_item(CancelPayButton(channel_id))
        return kind, build_embed(ticket, s), view
    if kind == "payout":
        fee = fee_percent(s)
        pay = payout_amount(ticket, fee)
        e = info_embed(
            "The customer confirmed the build. A Build Manager records the builder payout with "
            "the button below (`/bm force builder-paid` also works).")
        e.add_field(name="Builder payout", value=f"**{_money(pay)}**")
        if ticket.get("builder_id"):
            e.add_field(name="Builder", value=f"<@{ticket['builder_id']}>")
        view.add_item(BuilderPaidButton(channel_id))
        return kind, e, view
    return None, None, None


async def post_panel(channel, db, ticket: dict, kind: str, embed, view, content=None):
    """Send a payment panel at the bottom of the ticket, remember it, and remove the
    previous copy so there is only ever one live panel."""
    old = ticket.get("panel_msg_id")
    msg = await channel.send(content=content, embed=embed, view=view,
                             allowed_mentions=discord.AllowedMentions.none())
    await update_ticket(db, ticket["_id"], panel_msg_id=str(msg.id), panel_kind=kind)
    if old and str(old) != str(msg.id):
        try:
            await channel.get_partial_message(int(old)).delete()
        except discord.HTTPException:
            pass
    return msg


async def payment_finished(bot, watch, outcome: str, ev: dict):
    """Called exactly once by the watch: tell the ticket what happened."""
    channel = bot.get_channel(int(watch.ref))
    guild = bot.get_guild(int(watch.guild_id))
    db = getattr(bot, "db", None)
    if db is None:
        return
    if outcome == "confirmed":
        await update_ticket(db, int(watch.ref), payment_status="paid", paid_at=_now(),
                              paid_raw=str((ev or {}).get("raw") or "")[:200])
        await pl.log(db, watch.guild_id, "confirmed", watch.ref,
                      f"{watch.payer} paid {watch.receiver} {_money(watch.amount)}: {(ev or {}).get('raw')}")
        e = success_embed(
            f"**{watch.payer}** paid **{_money(watch.amount)}** to **{watch.receiver}**. "
            f"The payment is confirmed - a builder can take this build now.")
        if (ev or {}).get("raw"):
            e.add_field(name="Server message", value=f"```{(ev or {}).get('raw')}```", inline=False)
    elif outcome == "cancelled":
        await update_ticket(db, int(watch.ref), payment_status="pending")
        return
    else:
        await update_ticket(db, int(watch.ref), payment_status="pending")
        near = (watch.near_misses or [])[-3:]
        e = error_embed(
            f"No payment of **{_money(watch.amount)}** from **{watch.payer}** to "
            f"**{watch.receiver}** was seen in 5 minutes.")
        if near:
            e.add_field(name="Payments seen with a different amount",
                        value="```" + "\n".join(near) + "```", inline=False)
        await pl.log(db, watch.guild_id, "timeout", watch.ref,
                      f"no payment from {watch.payer} to {watch.receiver}")
    if channel is None:
        return
    try:
        await channel.send(embed=e, allowed_mentions=discord.AllowedMentions.none())
        if outcome == "confirmed":
            s = await settings(db, watch.guild_id)
            ping = [f"<@&{r}>" for r in (s.get("ping_role_ids") or [])]
            if ping:
                await channel.send(content=" ".join(ping)[:1900],
                                    allowed_mentions=discord.AllowedMentions(roles=True))
    except discord.HTTPException as e2:
        logger.warning(f"builds: couldn't post the payment result: {e2}")


async def confirm_delivery(bot, channel_id: int):
    """The customer confirmed: the builder can be paid."""
    db = getattr(bot, "db", None)
    ticket = await get_ticket(db, channel_id)
    if not ticket:
        return
    await update_ticket(db, channel_id, confirmed_at=_now(), status="delivered")
    await pl.log(db, ticket["guild_id"], "confirmed-delivery", channel_id,
                  f"customer confirmed ticket {channel_id}")
    channel = bot.get_channel(int(channel_id))
    if channel is None:
        return
    ticket = await get_ticket(db, channel_id) or ticket
    s = await settings(db, ticket["guild_id"])
    kind, embed, view = panel_payload(ticket, s)
    await post_panel(channel, db, ticket, kind, embed, view)


async def pay_builder(db, ticket) -> int:
    """Record the builder payout (amount - server fee). One entry per ticket, ever."""
    s = await settings(db, ticket["guild_id"])
    fee = fee_percent(s)
    payout = payout_amount(ticket, fee)
    if ticket.get("builder_paid"):
        return 0
    await ledger_add(db, ticket["guild_id"], ticket.get("builder_id") or "0", "payout", payout,
                      ticket["_id"], (f"build payout (set by a manager, no fee)" if ticket.get("payout_override") is not None
                                  else f"build payout (fee {fee}%)"))
    await update_ticket(db, ticket["_id"], builder_paid=True, status="closed", payout=payout,
                          closed_at=_now())
    await pl.log(db, ticket["guild_id"], "payout", ticket["_id"],
                  f"builder paid {_money(payout)} (fee {fee}%)")
    return payout


async def post_transcript(bot, ticket: dict, s: dict, by):
    """Save the ticket's messages (same format as normal ticket transcripts, so the dashboard
    Transcripts page opens it) and post a summary with a View Transcript button in the channel
    picked on the Build Service page. Does nothing when no channel is picked."""
    target_id = s.get("transcript_channel_id")
    if not target_id:
        return
    target = bot.get_channel(int(target_id))
    channel = bot.get_channel(int(ticket["_id"]))
    if target is None or channel is None:
        return
    from cogs import tickets as tk
    from database import models
    from config.settings import dashboard_base_url

    guild = channel.guild
    opener_id = int(ticket["opener_id"])
    opener_name = ticket.get("opener_name") or await tk._resolve_name(guild, opener_id)
    closer = by if isinstance(by, discord.Member) else guild.get_member(getattr(by, "id", 0)) or by
    reason = "Build ticket closed"
    oid = models.new_transcript_id()
    messages, image_count = await tk._build_transcript_messages(channel, str(oid))
    messages, trimmed = tk._fit_transcript(messages)
    transcript_id = await models.save_structured_transcript(
        oid, guild.id, channel.id, channel.name, opener_id, closer.id, reason,
        opener_name, closer.name, messages, trimmed,
        claimed_by_id=ticket.get("builder_id"), claimed_by_name=ticket.get("builder_name"),
        panel_name="Build Service", priority=None, ticket_type_id=None)
    embed = tk._transcript_embed(
        guild, channel, opener_id=opener_id, opener_name=opener_name, closer=closer,
        reason=reason, message_count=len(messages), image_count=image_count,
        transcript_id=transcript_id)
    embed.title = "🧱 Build Ticket Transcript"
    embed.add_field(name="🧱 Build", value=str(ticket.get("build_name") or "custom build")[:100], inline=True)
    view = None
    base = dashboard_base_url()
    if base:
        view = discord.ui.View()
        view.add_item(discord.ui.Button(
            style=discord.ButtonStyle.link, label="View Transcript", emoji="📄",
            url=f"{base}/guild/{guild.id}/transcripts/{transcript_id}"))
    await target.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())


async def close_ticket(bot, ticket: dict, by, forced: bool = False):
    db = getattr(bot, "db", None)
    if db is None:
        return
    await update_ticket(db, ticket["_id"], status="closed", closed_at=_now())
    await pl.log(db, ticket["guild_id"], "closed", ticket["_id"],
                  f"closed by {by}" + (" (forced)" if forced else ""))
    if ticket.get("payment_status") == "watching":
        watch = pw.WATCHES.get((ticket.get("player_ign") or "").lower().lstrip("."))
        if watch:
            watch.cancel_now()
    s = await settings(db, ticket["guild_id"])
    try:
        await post_transcript(bot, ticket, s, by)
    except Exception as e:      # a transcript problem must never stop the ticket closing
        logger.warning(f"builds: couldn't save/post the transcript: {e}")
    log_channel = bot.get_channel(int(s["log_channel_id"])) if s.get("log_channel_id") else None
    if log_channel is None:
        return
    e = base_embed(title="🔒 Build ticket closed", color=0xED4245,
                    description=f"<#{ticket['_id']}> · {ticket.get('build_name') or 'custom build'}")
    e.add_field(name="Price", value=_money(ticket.get("amount_due") or ticket.get("price")))
    e.add_field(name="Payment", value=PAY_LABEL.get(ticket.get("payment_status"), "?"))
    if ticket.get("builder_id"):
        e.add_field(name="Builder", value=f"<@{ticket['builder_id']}>")
    e.add_field(name="Closed by", value=getattr(by, "mention", str(by)), inline=False)
    try:
        await log_channel.send(embed=e, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as e2:
        logger.warning(f"builds: couldn't log the close: {e2}")


# ---------------------------------------------------------------------------
# files
# ---------------------------------------------------------------------------

def _bucket(db):
    from motor.motor_asyncio import AsyncIOMotorGridFSBucket
    return AsyncIOMotorGridFSBucket(db, bucket_name="build_files")


async def store_build_file(db, ticket, data: bytes, filename: str):
    """Store the delivered build file in GridFS: (file_id, filename) or (None, None)."""
    from bson import ObjectId
    if db is None:
        return None, None
    if len(data) > 25 * 1024 * 1024:
        return None, None
    try:
        file_id = ObjectId()
        stream = await _bucket(db).open_upload_stream(
            filename, _id=file_id,
            metadata={"guild_id": ticket["guild_id"], "ticket": ticket["_id"]})
        await stream.write(data)
        await stream.close()
        return str(file_id), filename[:100]
    except Exception as e:
        logger.error(f"builds: couldn't store the build file: {e}")
        return None, None


async def load_build_file(db, ticket):
    if db is None or not ticket.get("file_id"):
        return None
    try:
        from bson import ObjectId
        stream = await _bucket(db).open_download_stream(ObjectId(ticket["file_id"]))
        data = await stream.read()
        return discord.File(io.BytesIO(data), filename=ticket.get("filename") or "build.litematic")
    except Exception as e:
        logger.warning(f"builds: couldn't load the build file: {e}")
        return None


# ---------------------------------------------------------------------------
# builders, ledger, stats
# ---------------------------------------------------------------------------

async def builder_ign(db, user_id):
    if db is None:
        return None
    doc = await db["builder_profiles"].find_one({"_id": str(user_id)})
    return (doc or {}).get("ign")


async def set_builder_ign(db, guild_id, user_id, ign, by=None):
    if db is None:
        return
    fields = {"ign": (ign or None), "updated_at": _now(), "guild_id": str(guild_id)}
    if by:
        fields["updated_by"] = str(by)
    await db["builder_profiles"].update_one({"_id": str(user_id)}, {"$set": fields}, upsert=True)


async def ledger_add(db, guild_id, builder_id, kind, amount, ticket_id, note=""):
    if db is None:
        return
    try:
        await db["builder_ledger"].insert_one({
            "guild_id": str(guild_id), "builder_id": str(builder_id), "kind": str(kind),
            "amount": int(amount or 0), "ticket_id": str(ticket_id) if ticket_id else None,
            "note": str(note)[:300], "at": _now(),
        })
    except Exception as e:
        logger.warning(f"builds: couldn't write the ledger: {e}")


async def builder_stats(db, guild_id, user_id) -> dict:
    out = {"delivered": 0, "earned": 0, "paid": 0, "refunded": 0}
    if db is None:
        return out
    out["delivered"] = await db["build_tickets"].count_documents(
        {"guild_id": str(guild_id), "builder_id": str(user_id),
         "status": {"$in": ["delivered", "closed"]}})
    async for row in db["builder_ledger"].find({"guild_id": str(guild_id), "builder_id": str(user_id)}):
        amount = int(row.get("amount") or 0)
        kind = row.get("kind")
        if kind in ("earn", "payout"):
            out["earned"] += amount
            out["paid"] += amount
        elif kind == "refund":
            out["refunded"] += amount
        elif kind == "adjust":
            out["earned"] += amount
    return out


def stats_text(rows: dict) -> str:
    return (f"**Delivered builds:** {int(rows.get('delivered') or 0):,}\n"
            f"**Earned:** {_money(rows.get('earned'))}\n"
            f"**Paid out:** {_money(rows.get('paid'))}\n"
            f"**Refunded to customers:** {_money(rows.get('refunded'))}")


async def queue(db, guild_id) -> list:
    if db is None:
        return []
    return [t async for t in db["build_tickets"].find(
        {"guild_id": str(guild_id), "status": "open", "payment_status": "paid"})
        .sort("created_at", 1).limit(40)]


def queue_text(rows: list) -> str:
    if not rows:
        return ("Nothing is waiting. Only **paid** tickets go in the queue - an unpaid ticket "
                "starts the build only after the payment is confirmed or a Build Manager forces it.")
    lines = []
    for i, t in enumerate(rows, 1):
        lines.append(f"`{i}.` <#{t['_id']}> — {t.get('build_name') or 'custom build'} · "
                     f"**{_money(t.get('amount_due') or t.get('price'))}**")
    return "\n".join(lines)


async def recap(db, guild_id, period: str) -> dict:
    """Counts + money for a period: today / week / month / all."""
    out = {"tickets": 0, "paid": 0, "delivered": 0, "closed": 0, "money": 0, "payouts": 0}
    if db is None:
        return out
    query = {"guild_id": str(guild_id)}
    now = _now()
    if period == "today":
        query["created_at"] = {"$gte": now.replace(hour=0, minute=0, second=0, microsecond=0)}
    elif period == "week":
        query["created_at"] = {"$gte": now - timedelta(days=7)}
    elif period == "month":
        query["created_at"] = {"$gte": now - timedelta(days=30)}
    async for t in db["build_tickets"].find(query):
        out["tickets"] += 1
        if t.get("payment_status") == "paid":
            out["paid"] += 1
            out["money"] += int(t.get("amount_due") or t.get("price") or 0)
        if t.get("status") == "delivered":
            out["delivered"] += 1
        if t.get("status") == "closed":
            out["closed"] += 1
    async for row in db["builder_ledger"].find({**query, "kind": {"$in": ["payout", "earn"]}}):
        out["payouts"] += int(row.get("amount") or 0)
    return out


def recap_text(rows: dict) -> str:
    return (f"**Tickets:** {rows.get('tickets', 0):,} · **paid:** {rows.get('paid', 0):,} · "
            f"**delivered:** {rows.get('delivered', 0):,} · **closed:** {rows.get('closed', 0):,}\n"
            f"**Money received:** {_money(rows.get('money'))}\n"
            f"**Builder payouts:** {_money(rows.get('payouts'))}")


async def reviews_missing(db, guild_id) -> list:
    if db is None:
        return []
    return [t async for t in db["build_tickets"].find(
        {"guild_id": str(guild_id), "status": "closed", "review_requested": {"$ne": True}})
        .sort("closed_at", -1).limit(25)]


def review_text(rows: list) -> str:
    if not rows:
        return "Every closed ticket has had its review request."
    return "\n".join(f"<#{t['_id']}> — {t.get('build_name') or 'custom build'} · "
                     f"closed <t:{int(t['closed_at'].timestamp())}:R>"
                     if t.get("closed_at") else f"<#{t['_id']}>"
                     for t in rows)
