"""
Schematic registry (staff).

Build files that staff post (or FORWARD) in the configured watch channel(s) are copied into the
configured post channel as numbered records, and the staff member who forwarded one earns
points (dashboard -> Schematics for the channels, role and points).

  /schematic leaderboard                      the staff points board (NOT Pixel's XP /leaderboard)
  /schematic edit number:<SN> [...]           retitle / re-credit a record
  /schematic delete number:<SN>               delete a record (its points go with it)

Two different numbers, never mixed up:
  SN   (our number)    handed out by this registry, SN #1, #2, ... Used by edit / delete.
  original SN          a serial number the forwarded file ALREADY had ("SN 123", "#7 | Castle",
                       a card from another registry). Kept in its own field, taken out of the
                       title, and never used as our SN.

The title and description come from the text that came with the file, forwards included (a
forward keeps the original post's text and embed in message.message_snapshots). No text -> the
file name is the title.

Collections:
  schematic_settings  {_id: guild_id, role_id, points_default, forward_channel_ids, post_channel_id, seq}
  schematics          {guild_id, number (our SN), title, creator, description, original_sn, filename,
                       file_id, points, awarded_to, message_id, post_channel_id, status, created_at}
The file itself is kept in the GridFS bucket "schematic_files".
"""
import io
from datetime import datetime, timezone

import discord
from bson import ObjectId
from discord.ext import commands
from pymongo import ReturnDocument

from database.mongo import get_db
from utils.permissions import command_check
from utils.embeds import error_embed, base_embed, info_embed
from utils import schematic_points as sp
from utils.hierarchy import is_guild_owner
from utils.litematic import litematic_attachments
from utils.log import get_logger

logger = get_logger(__name__)

COLOR = 0x5865F2
NO_ACCESS = "Only the server owner or the picked schematic role can use this."


def _has_words(text: str) -> bool:
    """True when the text says more than just a serial-number header like '**SN #7**'."""
    return any(sp.split_sn(ln)[1] for ln in text.splitlines() if ln.strip())


def message_text(message) -> str:
    """All the text that came with a message: a forward's original text first (that is where
    the title lives), then any text the forwarder added. When the text is empty or only a
    serial-number header (a card from a registry), the embed's title / description is used too."""
    parts = []
    for src in [*(getattr(message, "message_snapshots", None) or []), message]:
        content = (getattr(src, "content", "") or "").strip()
        if content:
            parts.append(content)
        if content and _has_words(content):
            continue
        for e in (getattr(src, "embeds", None) or []):
            bits = [b for b in (getattr(e, "title", None), getattr(e, "description", None)) if b]
            if bits:
                parts.append("\n".join(bits))
                break
    return "\n".join(parts)


class Schematics(commands.Cog):
    @commands.hybrid_group(name="schematic", description="Schematic registry (staff)",
                           invoke_without_command=True)
    async def group(self, ctx: commands.Context):
        if ctx.invoked_subcommand is None:
            await ctx.send(embed=info_embed(
                "`/schematic leaderboard` for the points board, `/schematic edit` and "
                "`/schematic delete` by SN (the number on the post)."))

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    def _db(self):
        return getattr(self.bot, "db", None) or get_db()

    async def _settings(self, guild_id: int) -> dict:
        return await self._db()["schematic_settings"].find_one({"_id": str(guild_id)}) or {}

    def _bucket(self):
        from motor.motor_asyncio import AsyncIOMotorGridFSBucket
        return AsyncIOMotorGridFSBucket(self._db(), bucket_name="schematic_files")

    async def _may_manage(self, ctx) -> bool:
        """Server owner or the picked role. Discord's Administrator / Manage Server don't count."""
        if not isinstance(ctx.author, discord.Member):
            return False
        settings = await self._settings(ctx.guild.id)
        return sp.may_manage(settings, [r.id for r in ctx.author.roles],
                             bypass=is_guild_owner(ctx.author))

    async def _next_number(self, guild_id: int) -> int:
        """Reserve the next SN atomically (two forwards can't share one). Always ours:
        it never comes from the forwarded text."""
        doc = await self._db()["schematic_settings"].find_one_and_update(
            {"_id": str(guild_id)}, {"$inc": {"seq": 1}},
            upsert=True, return_document=ReturnDocument.AFTER)
        return int((doc or {}).get("seq", 1))

    # ── automatic registry ──────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None:
            return
        files = litematic_attachments(message)      # the message's own files + forwarded ones
        if not files:
            return
        settings = await self._settings(message.guild.id)
        watch = [str(c) for c in (settings.get("forward_channel_ids") or [])]
        if not watch or str(message.channel.id) not in watch:
            return
        if not settings.get("post_channel_id"):
            return
        await self._register(message, files, settings)

    async def _register(self, message: discord.Message, files: list, settings: dict):
        att = files[0]
        try:
            data = await att.read()
        except discord.HTTPException as e:
            logger.warning(f"schematics: couldn't read attachment: {e}")
            return
        if not isinstance(message.author, discord.Member):
            return
        parsed = sp.parse_forward_text(message_text(message), att.filename)
        number = await self._next_number(message.guild.id)
        file_id = ObjectId()
        try:
            stream = await self._bucket().open_upload_stream(
                att.filename, _id=file_id,
                metadata={"guild_id": str(message.guild.id), "number": number})
            await stream.write(data)
            await stream.close()
        except Exception as e:
            logger.error(f"schematics: couldn't store the file: {e}")
            file_id = None
        doc = {
            "guild_id": str(message.guild.id),
            "number": int(number),                      # OUR SN
            "title": parsed["title"],
            "creator": "",
            "description": parsed["description"],
            "original_sn": parsed["original_sn"],       # the file's own SN, if it came with one
            "filename": att.filename[:100],
            "file_id": str(file_id) if file_id else None,
            "points": sp.default_points(settings),
            "awarded_to": str(message.author.id),
            "source_channel_id": str(message.channel.id),
            "source_message_id": str(message.id),
            "post_channel_id": str(settings["post_channel_id"]),
            "message_id": None,
            "status": "posted",
            "created_at": datetime.now(timezone.utc),
        }
        post_channel = message.guild.get_channel(int(settings["post_channel_id"]))
        embed, f = await self._card(doc)
        try:
            msg = await post_channel.send(content=f"**SN #{number}**", embed=embed,
                                           files=[f] if f else [],
                                           allowed_mentions=discord.AllowedMentions.none())
            doc["message_id"] = str(msg.id)
        except (AttributeError, discord.HTTPException) as e:
            logger.warning(f"schematics: couldn't post SN #{number}: {e}")
        await self._db()["schematics"].insert_one(doc)

    async def _card(self, doc: dict):
        e = discord.Embed(title=f"🖼️ SN #{doc['number']} · {doc.get('title') or 'Untitled'}"[:256],
                          color=COLOR,
                          description=(doc.get("description") or "")[:4000] or None)
        if doc.get("creator"):
            e.add_field(name="Creator", value=str(doc["creator"])[:100])
        if doc.get("original_sn"):
            e.add_field(name="Original SN (from the source, not ours)",
                        value=f"`{str(doc['original_sn'])[:40]}`")
        if doc.get("filename"):
            e.add_field(name="File", value=f"`{doc['filename']}`")
        if doc.get("awarded_to"):
            e.add_field(name="Points", value=f"**{int(doc.get('points') or 0):,}** to <@{doc['awarded_to']}>")
        f = None
        if doc.get("file_id"):
            try:
                stream = await self._bucket().open_download_stream(ObjectId(doc["file_id"]))
                data = await stream.read()
                e.set_footer(text=f"{doc.get('filename') or 'build file'} · {len(data) / 1024:.0f} KB")
                f = discord.File(io.BytesIO(data), filename=doc.get("filename") or "build.litematic")
            except Exception as ex:
                logger.warning(f"schematics: couldn't load file for SN #{doc.get('number')}: {ex}")
        return e, f

    # ── commands ────────────────────────────────────────────────────────────
    @group.command(name="leaderboard", description="The schematic points leaderboard (staff)")
    @command_check()
    async def leaderboard(self, ctx: commands.Context):
        if ctx.guild is None:
            await ctx.send(embed=error_embed("This only works in a server."))
            return
        if not await self._may_manage(ctx):
            await ctx.send(embed=error_embed(NO_ACCESS))
            return
        settings = await self._settings(ctx.guild.id)
        pipeline = [
            {"$match": {"guild_id": str(ctx.guild.id), "status": "posted", "points": {"$gt": 0},
                        "awarded_to": {"$nin": [None, ""]}}},
            {"$group": {"_id": "$awarded_to", "points": {"$sum": "$points"}, "count": {"$sum": 1}}},
        ]
        rows = [(str(d["_id"]), int(d["points"]), int(d["count"]))
                async for d in self._db()["schematics"].aggregate(pipeline)]
        rows.sort(key=lambda r: (-r[1], -r[2], r[0]))
        e = base_embed(title="🏆 Schematic leaderboard", color=COLOR,
                       description=sp.render_leaderboard(rows[:sp.LEADERBOARD_SIZE]))
        e.set_footer(text=f"{sp.default_points(settings)} points per forwarded schematic")
        await ctx.send(embed=e, allowed_mentions=discord.AllowedMentions.none())

    @group.command(name="edit", description="Edit a record by its SN (title, creator, description, original SN, points)")
    @command_check()
    async def edit(self, ctx: commands.Context, number: int,
                   title: str = None, creator: str = None,
                   description: str = None, points: int = None,
                   original_sn: str = None):
        if ctx.guild is None or not await self._may_manage(ctx):
            await ctx.send(embed=error_embed(NO_ACCESS))
            return
        update = {}
        if title is not None:
            update["title"] = title[:200]
        if creator is not None:
            update["creator"] = creator[:100]
        if description is not None:
            update["description"] = description[:4000]
        if points is not None:
            update["points"] = sp.clamp_points(points, 0)
        if original_sn is not None:      # the file's own SN; "-" or "none" clears it
            v = original_sn.strip()[:40]
            update["original_sn"] = "" if v.lower() in ("-", "none", "clear") else v
        if not update:
            await ctx.send(embed=error_embed("Give at least one thing to change."))
            return
        res = await self._db()["schematics"].update_one(
            {"guild_id": str(ctx.guild.id), "number": int(number), "status": "posted"}, {"$set": update})
        if not res.matched_count:
            await ctx.send(embed=error_embed(f"There's no record **SN #{number}** in this server."))
            return
        await self._repost(ctx.guild.id, number)
        await ctx.send(embed=base_embed(description=f"Updated record **SN #{number}**."))

    @group.command(name="delete", description="Delete a record by its SN (its points go with it)")
    @command_check()
    async def delete(self, ctx: commands.Context, number: int):
        if ctx.guild is None or not await self._may_manage(ctx):
            await ctx.send(embed=error_embed(NO_ACCESS))
            return
        doc = await self._db()["schematics"].find_one_and_delete(
            {"guild_id": str(ctx.guild.id), "number": int(number)})
        if not doc:
            await ctx.send(embed=error_embed(f"There's no record **SN #{number}** in this server."))
            return
        if doc.get("file_id"):
            try:
                await self._bucket().delete(ObjectId(doc["file_id"]))
            except Exception as e:
                logger.warning(f"schematics: couldn't delete file for SN #{number}: {e}")
        if doc.get("post_channel_id") and doc.get("message_id"):
            try:
                channel = ctx.guild.get_channel(int(doc["post_channel_id"]))
                msg = await channel.fetch_message(int(doc["message_id"])) if channel else None
                if msg:
                    await msg.edit(
                        content=f"**SN #{number}** · deleted",
                        embed=discord.Embed(
                            title=f"🗑️ SN #{number} · {doc.get('title') or 'Untitled'}",
                            description="This record was deleted by staff.", color=0xED4245),
                        attachments=[])
            except Exception as e:
                logger.warning(f"schematics: couldn't update the post for SN #{number}: {e}")
        await ctx.send(embed=base_embed(description=f"Deleted record **SN #{number}** (and its points)."))

    async def _repost(self, guild_id: int, number: int):
        doc = await self._db()["schematics"].find_one(
            {"guild_id": str(guild_id), "number": int(number)})
        if not doc or not doc.get("post_channel_id") or not doc.get("message_id"):
            return
        guild = self.bot.get_guild(int(guild_id))
        channel = guild.get_channel(int(doc["post_channel_id"])) if guild else None
        if channel is None:
            return
        try:
            msg = await channel.fetch_message(int(doc["message_id"]))
            embed, _f = await self._card(doc)
            await msg.edit(embed=embed)
        except Exception as e:
            logger.warning(f"schematics: couldn't update post SN #{number}: {e}")


async def setup(bot: commands.Bot):
    await bot.add_cog(Schematics(bot))
