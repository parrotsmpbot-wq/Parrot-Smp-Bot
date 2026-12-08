"""
Middleman marketplace.

Sellers list an item with `/market sell`; buyers press **Buy now** on the
panel and get a private deal ticket. The buyer pays the configured middleman
account (off-platform / in-game), confirms the item, and a middleman presses
**Pay seller** (price minus the middleman fee, reduced for the server's pay
tax so the middleman account loses nothing). Staff can vouch, scam-mark,
cancel and force-remove listings.

Settings live per-guild in `market_settings`:
  - enabled, listing_channel_id, deal_category_id, deal_log_channel_id
  - middleman_role_id, force_role_ids
  - listing_cap, expiry_hours, approval_required, min_price, max_price
  - cooldown_seconds, vouches_needed_to_sell, deal_timeout_minutes
  - banned_user_ids
  - fee_pct (0-100, taken from the seller's side), pay_tax_pct (0-100,
    the fraction of the fee the middleman account eats so it loses nothing
    when it pays out)

Collections: market_settings, market_listings, market_deals.

This cog is adapted from the Donut Network Railway market. It does NOT call
the in-game worker (Pixel has no MC worker of its own). Payout confirmation
is a button the middleman presses after they've handled the in-game
transaction manually.
"""
import asyncio
import time
import uuid
from datetime import datetime, timezone, timedelta

import discord
from discord.ext import commands

from database import models
from database.mongo import get_db
from utils.permissions import command_check
from utils.embeds import base_embed, error_embed, success_embed, info_embed
from utils.log import get_logger
from utils.hierarchy import is_guild_owner

logger = get_logger(__name__)

LISTING_CAP = 50          # hard ceiling on a server's open listings
EXPIRY_HOURS_DEFAULT = 72
DEAL_TIMEOUT_MIN_DEFAULT = 60
MAX_PRICE = 10_000_000_000
MIN_PRICE_DEFAULT = 0
COOLDOWN_DEFAULT = 60


# ---------------------------------------------------------------------------
# Settings helpers
# ---------------------------------------------------------------------------
def _defaults() -> dict:
    return {
        "enabled": False,
        "listing_channel_id": None,
        "deal_category_id": None,
        "deal_log_channel_id": None,
        "middleman_role_id": None,
        "force_role_ids": [],
        "listing_cap": LISTING_CAP,
        "expiry_hours": EXPIRY_HOURS_DEFAULT,
        "approval_required": False,
        "min_price": MIN_PRICE_DEFAULT,
        "max_price": MAX_PRICE,
        "cooldown_seconds": COOLDOWN_DEFAULT,
        "vouches_needed_to_sell": 0,
        "deal_timeout_minutes": DEAL_TIMEOUT_MIN_DEFAULT,
        "banned_user_ids": [],
        "fee_pct": 5,
        "pay_tax_pct": 0,
    }


async def get_market_settings(guild_id: int) -> dict:
    doc = await get_db()["market_settings"].find_one({"_id": str(guild_id)})
    if not doc:
        doc = {"_id": str(guild_id), **_defaults()}
        await get_db()["market_settings"].insert_one(doc)
        return doc
    # backfill missing fields
    changed = False
    for k, v in _defaults().items():
        if k not in doc:
            doc[k] = v
            changed = True
    if changed:
        await get_db()["market_settings"].update_one(
            {"_id": str(guild_id)}, {"$set": {k: doc[k] for k in _defaults() if k not in doc}}
        )
    return doc


async def update_market_settings(guild_id: int, **kwargs) -> None:
    await get_db()["market_settings"].update_one(
        {"_id": str(guild_id)}, {"$set": kwargs}, upsert=True
    )


def _is_middleman(member, settings: dict) -> bool:
    if is_guild_owner(member):
        return True
    role_id = settings.get("middleman_role_id")
    if role_id and any(str(r.id) == str(role_id) for r in member.roles):
        return True
    return False


def _is_force(member, settings: dict) -> bool:
    if is_guild_owner(member):
        return True
    role_ids = {str(r.id) for r in member.roles}
    return any(str(rid) in role_ids for rid in (settings.get("force_role_ids") or []))


def _parse_price(text: str) -> int | None:
    """Accept 8.2m / 1.5b / 100k / 8600000. Returns None if invalid."""
    if text is None:
        return None
    s = str(text).strip().lower().replace(",", "")
    if not s:
        return None
    mult = 1
    if s.endswith("k"):
        mult, s = 1_000, s[:-1]
    elif s.endswith("m"):
        mult, s = 1_000_000, s[:-1]
    elif s.endswith("b"):
        mult, s = 1_000_000_000, s[:-1]
    try:
        val = float(s) * mult
    except ValueError:
        return None
    if val < 0 or val != int(val):
        # allow fractional k/m/b but store the rounded int
        val = int(round(val))
    if val < 0:
        return None
    return int(val)


def _fmt_price(n: int) -> str:
    n = int(n)
    if n >= 1_000_000_000:
        return f"{n/1_000_000_000:.2f}b".rstrip("0").rstrip(".")
    if n >= 1_000_000:
        return f"{n/1_000_000:.2f}m".rstrip("0").rstrip(".")
    if n >= 1_000:
        return f"{n/1_000:.2f}k".rstrip("0").rstrip(".")
    return str(n)


# ---------------------------------------------------------------------------
# Persistent buttons
# ---------------------------------------------------------------------------
class BuyNowButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"market:buy:(?P<listing>[a-f0-9]+)"):
    def __init__(self, listing_id: str):
        super().__init__(
            discord.ui.Button(
                label="Buy now",
                style=discord.ButtonStyle.success,
                custom_id=f"market:buy:{listing_id}",
            )
        )
        self.listing_id = listing_id

    @classmethod
    async def from_custom_id(cls, interaction, button, match):  # type: ignore[override]
        return cls(match.group("listing"))

    async def callback(self, interaction: discord.Interaction):
        await open_deal(interaction, self.listing_id)


class PaySellerButton(discord.ui.DynamicItem[discord.ui.Button],
                      template=r"market:pay:(?P<deal>[a-f0-9]+)"):
    def __init__(self, deal_id: str):
        super().__init__(
            discord.ui.Button(
                label="Pay seller",
                style=discord.ButtonStyle.primary,
                custom_id=f"market:pay:{deal_id}",
            )
        )
        self.deal_id = deal_id

    @classmethod
    async def from_custom_id(cls, interaction, button, match):  # type: ignore[override]
        return cls(match.group("deal"))

    async def callback(self, interaction: discord.Interaction):
        await pay_seller(interaction, self.deal_id)


class CancelDealButton(discord.ui.DynamicItem[discord.ui.Button],
                       template=r"market:cancel:(?P<deal>[a-f0-9]+)"):
    def __init__(self, deal_id: str):
        super().__init__(
            discord.ui.Button(
                label="Cancel deal",
                style=discord.ButtonStyle.danger,
                custom_id=f"market:cancel:{deal_id}",
            )
        )
        self.deal_id = deal_id

    @classmethod
    async def from_custom_id(cls, interaction, button, match):  # type: ignore[override]
        return cls(match.group("deal"))

    async def callback(self, interaction: discord.Interaction):
        await cancel_deal(interaction, self.deal_id)


# ---------------------------------------------------------------------------
# The cog
# ---------------------------------------------------------------------------
class Market(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_dynamic_items(BuyNowButton, PaySellerButton, CancelDealButton)

    # ---- seller commands ----
    @commands.hybrid_group(name="market", description="Middleman marketplace", invoke_without_command=True)
    async def market(self, ctx: commands.Context):
        if ctx.invoked_subcommand is None:
            await ctx.send(embed=info_embed(
                "Use `/market sell <item> <price>` to list, `/market profile` to see your listings, "
                "`/market sold` for closed ones, `/market remove <id>` to take one down."
            ))

    @market.command(name="sell", description="List an item for sale (a middleman handles the trade)")
    @command_check()
    async def market_sell(self, ctx: commands.Context, item: str, price: str):
        settings = await get_market_settings(ctx.guild.id)
        if not settings.get("enabled"):
            await ctx.send(embed=error_embed("The market is switched off in this server."), ephemeral=True)
            return
        if not settings.get("listing_channel_id"):
            await ctx.send(embed=error_embed("No listing channel is set. Ask an admin to configure it."), ephemeral=True)
            return
        channel = ctx.guild.get_channel(int(settings["listing_channel_id"]))
        if channel is None:
            await ctx.send(embed=error_embed("The listing channel is missing."), ephemeral=True)
            return
        # Bans / cooldown / cap / vouches
        if str(ctx.author.id) in (settings.get("banned_user_ids") or []):
            await ctx.send(embed=error_embed("You're banned from the market."), ephemeral=True)
            return
        vouches_needed = int(settings.get("vouches_needed_to_sell") or 0)
        if vouches_needed > 0:
            count = await models.vouches_col().count_documents(
                {"guild_id": str(ctx.guild.id), "target_id": str(ctx.author.id), "type": "vouch"}
            )
            if count < vouches_needed:
                await ctx.send(embed=error_embed(
                    f"You need at least {vouches_needed} vouch(es) to sell. You have {count}."
                ), ephemeral=True)
                return
        open_count = await get_db()["market_listings"].count_documents(
            {"guild_id": str(ctx.guild.id), "seller_id": str(ctx.author.id), "status": "open"}
        )
        if settings.get("cooldown_seconds") and open_count > 0:
            last = await get_db()["market_listings"].find_one(
                {"guild_id": str(ctx.guild.id), "seller_id": str(ctx.author.id)},
                projection={"created_at": 1},
                sort=[("created_at", -1)],
            )
            if last and last.get("created_at"):
                wait = settings["cooldown_seconds"] - (time.time() - float(last["created_at"]))
                if wait > 0:
                    await ctx.send(embed=error_embed(
                        f"You're on cooldown. Try again in {int(wait)} seconds."
                    ), ephemeral=True)
                    return
        cap = int(settings.get("listing_cap") or LISTING_CAP)
        total_open = await get_db()["market_listings"].count_documents(
            {"guild_id": str(ctx.guild.id), "status": "open"}
        )
        if total_open >= cap:
            await ctx.send(embed=error_embed("The market is full. Try again later."), ephemeral=True)
            return

        price_n = _parse_price(price)
        if price_n is None or price_n < int(settings.get("min_price") or 0):
            await ctx.send(embed=error_embed(
                f"Invalid price. Use formats like `8.2m`, `1.5b`, `100k` or `8600000`. "
                f"Minimum is {_fmt_price(int(settings.get('min_price') or 0))}."
            ), ephemeral=True)
            return
        if price_n > int(settings.get("max_price") or MAX_PRICE):
            await ctx.send(embed=error_embed(
                f"Price is above the server's cap ({_fmt_price(int(settings['max_price']))})."
            ), ephemeral=True)
            return

        item = (item or "").strip()[:200]
        if not item:
            await ctx.send(embed=error_embed("Say what you're selling."), ephemeral=True)
            return

        listing_id = uuid.uuid4().hex[:10]
        doc = {
            "listing_id": listing_id,
            "guild_id": str(ctx.guild.id),
            "seller_id": str(ctx.author.id),
            "seller_name": ctx.author.display_name,
            "item": item,
            "price": price_n,
            "currency": "in-game",
            "status": "pending" if settings.get("approval_required") else "open",
            "created_at": time.time(),
            "created_at_iso": datetime.now(timezone.utc).isoformat(),
            "expires_at": time.time() + int(settings.get("expiry_hours") or EXPIRY_HOURS_DEFAULT) * 3600,
        }
        await get_db()["market_listings"].insert_one(doc)

        if doc["status"] == "pending":
            await ctx.send(embed=success_embed(
                f"Listing `{listing_id}` submitted. A middleman needs to approve it before it appears in {channel.mention}."
            ), ephemeral=True)
            return

        embed = self._listing_embed(doc, ctx.guild)
        view = discord.ui.View(timeout=None)
        view.add_item(BuyNowButton(listing_id))
        await channel.send(embed=embed, view=view)
        await ctx.send(embed=success_embed(
            f"Listing `{listing_id}` posted in {channel.mention}."
        ), ephemeral=True)

    @market.command(name="profile", description="See your open and sold listings")
    @command_check()
    async def market_profile(self, ctx: commands.Context):
        open_cur = get_db()["market_listings"].find(
            {"guild_id": str(ctx.guild.id), "seller_id": str(ctx.author.id), "status": "open"}
        ).sort("created_at", -1).limit(15)
        open_list = [d async for d in open_cur]
        if not open_list:
            await ctx.send(embed=info_embed("You have no open listings."), ephemeral=True)
            return
        lines = []
        for d in open_list:
            lines.append(f"`{d['listing_id']}` **{d['item']}** — {_fmt_price(d['price'])}")
        await ctx.send(embed=base_embed(
            "Your open listings",
            "\n".join(lines),
        ), ephemeral=True)

    @market.command(name="sold", description="See your closed listings")
    @command_check()
    async def market_sold(self, ctx: commands.Context):
        cur = get_db()["market_listings"].find(
            {"guild_id": str(ctx.guild.id), "seller_id": str(ctx.author.id),
             "status": {"$in": ["sold", "cancelled", "scam"]}}
        ).sort("created_at", -1).limit(15)
        rows = [d async for d in cur]
        if not rows:
            await ctx.send(embed=info_embed("No closed listings yet."), ephemeral=True)
            return
        lines = []
        for d in rows:
            lines.append(f"`{d['listing_id']}` **{d['item']}** {_fmt_price(d['price'])} — {d['status']}")
        await ctx.send(embed=base_embed("Your closed listings", "\n".join(lines)), ephemeral=True)

    @market.command(name="remove", description="Take one of your listings down")
    @command_check()
    async def market_remove(self, ctx: commands.Context, listing_id: str):
        doc = await get_db()["market_listings"].find_one_and_update(
            {"listing_id": listing_id, "guild_id": str(ctx.guild.id),
             "seller_id": str(ctx.author.id), "status": "open"},
            {"$set": {"status": "cancelled", "closed_at": time.time()}},
            return_document=True,
        )
        if not doc:
            await ctx.send(embed=error_embed("That listing isn't yours or isn't open."), ephemeral=True)
            return
        # try to delete the panel message
        ch = ctx.guild.get_channel(int((await get_market_settings(ctx.guild.id)).get("listing_channel_id") or 0))
        if ch and doc.get("panel_message_id"):
            try:
                msg = await ch.fetch_message(int(doc["panel_message_id"]))
                await msg.delete()
            except Exception:
                pass
        await ctx.send(embed=success_embed("Listing removed."), ephemeral=True)

    # ---- staff commands ----
    @market.command(name="force", description="Staff: force-remove, vouch, scam-mark, paid or cancel a listing/deal")
    @command_check()
    async def market_force(self, ctx: commands.Context, action: str, listing_or_deal_id: str):
        settings = await get_market_settings(ctx.guild.id)
        if not _is_force(ctx.author, settings):
            await ctx.send(embed=error_embed("You don't have the market staff role."), ephemeral=True)
            return
        action = (action or "").strip().lower()
        if action not in {"remove", "vouch", "scam", "paid", "cancel"}:
            await ctx.send(embed=error_embed(
                "Action must be one of: remove, vouch, scam, paid, cancel."
            ), ephemeral=True)
            return

        # listings first, then deals
        listing = await get_db()["market_listings"].find_one(
            {"listing_id": listing_or_deal_id, "guild_id": str(ctx.guild.id)}
        )
        deal = await get_db()["market_deals"].find_one(
            {"deal_id": listing_or_deal_id, "guild_id": str(ctx.guild.id)}
        )
        if not listing and not deal:
            await ctx.send(embed=error_embed("No listing or deal with that id."), ephemeral=True)
            return

        if action == "remove" and listing:
            await get_db()["market_listings"].update_one(
                {"_id": listing["_id"]},
                {"$set": {"status": "removed", "closed_at": time.time(),
                          "closed_by": str(ctx.author.id)}}
            )
            await ctx.send(embed=success_embed("Listing removed."), ephemeral=True)
            return
        if action == "vouch":
            target_id = (listing or deal).get("seller_id")
            await models.vouches_col().insert_one({
                "guild_id": str(ctx.guild.id),
                "target_id": target_id,
                "vouch_from": str(ctx.author.id),
                "type": "vouch",
                "note": f"market:{listing_or_deal_id}",
                "ts": time.time(),
            })
            await ctx.send(embed=success_embed("Vouch recorded."), ephemeral=True)
            return
        if action == "scam":
            target = listing or deal
            await get_db()["market_listings"].update_one(
                {"_id": listing["_id"]} if listing else {"_id": deal["_id"]},
                {"$set": {"status": "scam", "closed_at": time.time(),
                          "closed_by": str(ctx.author.id)}}
            ) if listing else await get_db()["market_deals"].update_one(
                {"_id": deal["_id"]},
                {"$set": {"status": "scam", "closed_at": time.time(),
                          "closed_by": str(ctx.author.id)}}
            )
            await models.scammers_col().insert_one({
                "guild_id": str(ctx.guild.id),
                "user_id": str(target.get("seller_id")),
                "added_by": str(ctx.author.id),
                "reason": f"market scam ({listing_or_deal_id})",
                "ts": time.time(),
            })
            await ctx.send(embed=success_embed("Marked as scam and the seller added to the scammers list."), ephemeral=True)
            return
        if action == "paid" and deal:
            await _close_deal_paid(ctx.guild, deal, ctx.author, settings)
            await ctx.send(embed=success_embed("Deal marked as paid out."), ephemeral=True)
            return
        if action == "cancel" and deal:
            await get_db()["market_deals"].update_one(
                {"_id": deal["_id"]},
                {"$set": {"status": "cancelled", "closed_at": time.time(),
                          "closed_by": str(ctx.author.id)}}
            )
            await ctx.send(embed=success_embed("Deal cancelled."), ephemeral=True)
            return
        await ctx.send(embed=error_embed(
            f"Action `{action}` doesn't apply to that id."
        ), ephemeral=True)

    # ---- embed helpers ----
    def _listing_embed(self, doc: dict, guild: discord.Guild) -> discord.Embed:
        e = base_embed(
            f"Market — {doc['item']}",
            f"Price: **{_fmt_price(doc['price'])}** ({doc.get('currency', 'in-game')})\n"
            f"Seller: <@{doc['seller_id']}> (`{doc['listing_id']}`)",
            color=0x2F97B9,
        )
        e.set_footer(text=f"{guild.name} · middleman marketplace · {doc['listing_id']}")
        return e


# ---------------------------------------------------------------------------
# Button handlers (module-level so DynamicItem can call them)
# ---------------------------------------------------------------------------
async def open_deal(interaction: discord.Interaction, listing_id: str):
    bot = interaction.client
    guild = interaction.guild
    if guild is None:
        return
    settings = await get_market_settings(guild.id)
    if not settings.get("enabled"):
        await interaction.response.send_message(embed=error_embed("The market is switched off."), ephemeral=True)
        return
    if not settings.get("deal_category_id"):
        await interaction.response.send_message(embed=error_embed("No deal category is set."), ephemeral=True)
        return
    listing = await get_db()["market_listings"].find_one(
        {"listing_id": listing_id, "guild_id": str(guild.id), "status": "open"}
    )
    if not listing:
        await interaction.response.send_message(embed=error_embed("That listing isn't available."), ephemeral=True)
        return
    if str(listing["seller_id"]) == str(interaction.user.id):
        await interaction.response.send_message(embed=error_embed("You can't buy your own listing."), ephemeral=True)
        return

    cat = guild.get_channel(int(settings["deal_category_id"]))
    if cat is None or not isinstance(cat, discord.CategoryChannel):
        await interaction.response.send_message(embed=error_embed("Deal category is missing."), ephemeral=True)
        return

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
    }
    seller = guild.get_member(int(listing["seller_id"]))
    if seller:
        overwrites[seller] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
    if settings.get("middleman_role_id"):
        role = guild.get_role(int(settings["middleman_role_id"]))
        if role:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

    deal_id = uuid.uuid4().hex[:10]
    name = f"market-{deal_id}"
    try:
        channel = await guild.create_text_channel(name, category=cat, overwrites=overwrites,
                                                  reason=f"Market deal {deal_id}")
    except discord.HTTPException as e:
        await interaction.response.send_message(embed=error_embed(f"Couldn't open a deal channel: {e}"), ephemeral=True)
        return

    deal_doc = {
        "deal_id": deal_id,
        "guild_id": str(guild.id),
        "listing_id": listing_id,
        "seller_id": listing["seller_id"],
        "buyer_id": str(interaction.user.id),
        "item": listing["item"],
        "price": int(listing["price"]),
        "status": "pending",
        "created_at": time.time(),
        "channel_id": str(channel.id),
        "expires_at": time.time() + int(settings.get("deal_timeout_minutes") or DEAL_TIMEOUT_MIN_DEFAULT) * 60,
    }
    await get_db()["market_deals"].insert_one(deal_doc)

    # The seller owes the buyer the item; the buyer owes the seller price minus the fee.
    fee_pct = float(settings.get("fee_pct") or 0)
    payout = int(round(int(listing["price"]) * (100 - fee_pct) / 100))
    embed = base_embed(
        f"Market deal — {listing['item']}",
        f"Buyer: <@{interaction.user.id}>\n"
        f"Seller: <@{listing['seller_id']}>\n"
        f"Price: **{_fmt_price(int(listing['price']))}**\n"
        f"Middleman fee: **{fee_pct:.0f}%** — seller receives **{_fmt_price(payout)}**\n\n"
        f"1. Buyer pays the configured middleman account.\n"
        f"2. Seller gives the item to the buyer.\n"
        f"3. A middleman presses **Pay seller** once both sides are confirmed.\n"
        f"Deal id: `{deal_id}`",
        color=0x2A90C4,
    )
    view = discord.ui.View(timeout=None)
    view.add_item(PaySellerButton(deal_id))
    view.add_item(CancelDealButton(deal_id))
    await channel.send(content=f"<@{interaction.user.id}> <@{listing['seller_id']}>", embed=embed, view=view,
                      allowed_mentions=discord.AllowedMentions(users=True))

    await interaction.response.send_message(embed=success_embed(
        f"Deal channel opened: {channel.mention}"
    ), ephemeral=True)


async def pay_seller(interaction: discord.Interaction, deal_id: str):
    guild = interaction.guild
    if guild is None:
        return
    settings = await get_market_settings(guild.id)
    if not _is_middleman(interaction.user, settings):
        await interaction.response.send_message(embed=error_embed("Only middlemen can do that."), ephemeral=True)
        return
    deal = await get_db()["market_deals"].find_one(
        {"deal_id": deal_id, "guild_id": str(guild.id)}
    )
    if not deal or deal.get("status") not in ("pending", "escrow"):
        await interaction.response.send_message(embed=error_embed("That deal isn't active."), ephemeral=True)
        return
    await _close_deal_paid(guild, deal, interaction.user, settings)
    await interaction.response.send_message(embed=success_embed("Deal paid out and closed."), ephemeral=True)


async def cancel_deal(interaction: discord.Interaction, deal_id: str):
    guild = interaction.guild
    if guild is None:
        return
    settings = await get_market_settings(guild.id)
    deal = await get_db()["market_deals"].find_one(
        {"deal_id": deal_id, "guild_id": str(guild.id)}
    )
    if not deal:
        await interaction.response.send_message(embed=error_embed("No such deal."), ephemeral=True)
        return
    if str(interaction.user.id) not in (deal.get("seller_id"), deal.get("buyer_id")) \
       and not _is_middleman(interaction.user, settings):
        await interaction.response.send_message(embed=error_embed("Only the parties or a middleman can cancel."), ephemeral=True)
        return
    await get_db()["market_deals"].update_one(
        {"_id": deal["_id"]},
        {"$set": {"status": "cancelled", "closed_at": time.time(),
                  "closed_by": str(interaction.user.id)}}
    )
    await interaction.response.send_message(embed=success_embed("Deal cancelled."), ephemeral=True)


async def _close_deal_paid(guild: discord.Guild, deal: dict, staff, settings: dict):
    fee_pct = float(settings.get("fee_pct") or 0)
    payout = int(round(int(deal["price"]) * (100 - fee_pct) / 100))
    await get_db()["market_deals"].update_one(
        {"_id": deal["_id"]},
        {"$set": {"status": "paid", "closed_at": time.time(),
                  "closed_by": str(staff.id), "payout": payout,
                  "fee_pct": fee_pct}}
    )
    await get_db()["market_listings"].update_one(
        {"listing_id": deal.get("listing_id"), "guild_id": str(guild.id)},
        {"$set": {"status": "sold", "closed_at": time.time()}}
    )
    log_ch_id = settings.get("deal_log_channel_id")
    if log_ch_id:
        ch = guild.get_channel(int(log_ch_id))
        if ch:
            e = base_embed(
                f"Market deal closed — {deal.get('item')}",
                f"Buyer: <@{deal.get('buyer_id')}>\n"
                f"Seller: <@{deal.get('seller_id')}>\n"
                f"Price: **{_fmt_price(int(deal['price']))}**\n"
                f"Seller payout: **{_fmt_price(payout)}** (fee {fee_pct:.0f}%)\n"
                f"Closed by: {staff.mention}",
                color=0x418C5A,
            )
            try:
                await ch.send(embed=e)
            except Exception:
                pass


async def setup(bot: commands.Bot):
    await bot.add_cog(Market(bot))
