"""
Partner counter.

The dashboard picks a channel and a role. Each Discord invite link posted in that channel by a
member with that role adds 1 to their partner count (a message with two links adds 2).
/partner leaderboard shows everyone, or one member when a user is given. Counts reset only from the
dashboard (Partner Counter page).

The command is /partner leaderboard (formerly /partnercount; the group name keeps the old
first word out of the way of Pixel's other commands).
Collections (shared with the dashboard): partner_settings, partner_counts.
"""
import typing

import discord
from discord.ext import commands

from utils.permissions import command_check
from utils.embeds import error_embed, info_embed
from utils import partner_counter as pc
from utils.log import get_logger
from utils.hierarchy import is_guild_owner, has_explicit_perm

logger = get_logger(__name__)


class Partners(commands.Cog):
    @commands.hybrid_group(name="partner", description="Partner counter",
                           invoke_without_command=True)
    async def group(self, ctx: commands.Context):
        if ctx.invoked_subcommand is None:
            await ctx.send(embed=info_embed(
                "Use `/partner leaderboard` to see the counts (optionally for one member)."))

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        db = getattr(self.bot, "db", None)
        if db is None:
            logger.warning("partners: no database, cog idle")
            return
        try:
            await db["partner_counts"].create_index(
                [("guild_id", 1), ("user_id", 1)], unique=True)
        except Exception as e:
            logger.warning("partners: index failed: %s", e)

    def _db(self):
        return getattr(self.bot, "db", None)

    # ── counting ─────────────────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or not isinstance(message.author, discord.Member):
            return
        links = pc.count_invites(message.content)   # cheap check first, DB only when there is a link
        if links == 0:
            return
        db = self._db()
        if db is None:
            return
        settings = await db["partner_settings"].find_one({"_id": str(message.guild.id)}) or {}
        if not settings.get("channel_id") or str(message.channel.id) != settings["channel_id"]:
            return
        role_id = settings.get("role_id") or ""
        if not role_id or role_id not in {str(r.id) for r in message.author.roles}:
            return
        links = pc.links_to_count(links, settings.get("max_links"), bool(settings.get("halve_over_cap")))
        try:
            await db["partner_counts"].update_one(
                {"guild_id": str(message.guild.id), "user_id": str(message.author.id)},
                {"$inc": {"count": links}, "$set": {"name": message.author.display_name}}, upsert=True)
        except Exception as e:
            logger.warning("partners: count update failed: %s", e)

    # ── /partner leaderboard ─────────────────────────────────────────────────
    @group.command(name="leaderboard", description="Show partner counts (everyone, or one member)")
    @command_check()
    async def leaderboard(self, ctx: commands.Context,
                          user: typing.Optional[discord.Member] = None):
        db = self._db()
        if db is None or ctx.guild is None:
            await ctx.send(embed=error_embed("Partner counts are not available right now."))
            return
        gid = str(ctx.guild.id)
        settings = await db["partner_settings"].find_one({"_id": gid}) or {}
        if not isinstance(ctx.author, discord.Member):
            return
        if not pc.may_use_command(settings, [r.id for r in ctx.author.roles], False,
                                  has_explicit_perm(ctx.author, "manage_guild"),
                                  bypass=is_guild_owner(ctx.author)):
            await ctx.send(embed=error_embed(
                "Only admins, Manage Server members or the picked role can use this."))
            return
        if user is not None:
            doc = await db["partner_counts"].find_one({"guild_id": gid, "user_id": str(user.id)}) or {}
            n = int(doc.get("count", 0))
            text = f"<@{user.id}> — {n} partner{'' if n == 1 else 's'}"
            embed = discord.Embed(title="🤝 Partner Count", description=text, color=0x5865F2)
        else:
            cursor = [d async for d in db["partner_counts"].find(
                {"guild_id": gid, "count": {"$gt": 0}}, {"user_id": 1, "count": 1})]
            rows = pc.sort_rows([(d["user_id"], int(d["count"])) for d in cursor])
            embed = discord.Embed(title="🤝 Partner Count", description=pc.render_list(rows), color=0x5865F2)
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: commands.Bot):
    await bot.add_cog(Partners(bot))
