"""
Schematic posting: render a .litematic / .schem / .nbt file and post it to a
configured channel as an embed.

This is the dashboard-driven side of schematic sharing: an admin opens the
Schematics page (sidebar -> Schematics), picks a channel + allow role + a
title + description, drops a file in, and the bot renders it and posts the
embed with the isometric preview to that channel. The bot's existing
`cogs/render.py` does the heavy lifting (parse + render); this cog owns
the per-server config + the post endpoint.

There's also a slash command: `/schematic post <file> <title>` posts one
ad-hoc (admin-only until enabled on Command Permissions).

Settings live per-guild in `schematic_settings`:
  - channel_id (where posts go)
  - allow_role_ids (who can post via the slash command; the dashboard page
    is gated by Manage Server already)
  - default_title (optional, used when the poster doesn't set one)

Posts are remembered in `schematic_posts` for the gallery.
"""
import base64, io, time, uuid
from datetime import datetime, timezone

import discord
from discord.ext import commands, tasks

from database import models
from database.mongo import get_db
from utils.permissions import command_check
from utils.embeds import base_embed, error_embed, success_embed
from utils.litematic import LitematicError, is_schematic_name
from utils.log import get_logger
from cogs.render import load_schematic, get_png, card as render_card, COLOR
from utils.hierarchy import is_guild_owner

logger = get_logger(__name__)

MAX_FILE_BYTES = 25 * 1024 * 1024
TITLE_MAX = 200
DESC_MAX = 1000
SCHEMATIC_TASK = "schematic_post"


def _defaults() -> dict:
    return {
        "channel_id": None,
        "allow_role_ids": [],
        "default_title": "",
    }


async def get_schematic_settings(guild_id: int) -> dict:
    doc = await get_db()["schematic_settings"].find_one({"_id": str(guild_id)})
    if not doc:
        doc = {"_id": str(guild_id), **_defaults()}
        await get_db()["schematic_settings"].insert_one(doc)
        return doc
    for k, v in _defaults().items():
        doc.setdefault(k, v)
    return doc


async def update_schematic_settings(guild_id: int, **kwargs) -> None:
    await get_db()["schematic_settings"].update_one(
        {"_id": str(guild_id)}, {"$set": kwargs}, upsert=True
    )


async def _post_schematic(bot, *, guild_id: int, channel_id: int,
                          filename: str, data: bytes,
                          title: str, description: str,
                          posted_by: str) -> dict:
    """Render the file and post the embed to the channel. Returns the post doc
    or raises on failure."""
    guild = bot.get_guild(guild_id)
    if guild is None:
        raise RuntimeError("Bot isn't in that server.")
    channel = guild.get_channel(channel_id)
    if channel is None or not isinstance(channel, discord.TextChannel):
        raise RuntimeError("That channel doesn't exist or isn't a text channel.")

    # Make a fake Attachment-like object so load_schematic works (it reads att.id + att.size + att.filename + att.read)
    class _FakeAtt:
        def __init__(self, filename, data):
            self.id = hash((filename, len(data))) & 0xFFFFFFFFFF
            self.size = len(data)
            self.filename = filename
            self._data = data
        async def read(self):
            return self._data
        async def save(self, fp, *, seek_begin=True, use_cached=False):
            fp.write(self._data)

    att = _FakeAtt(filename, data)
    schem = await load_schematic(att)
    png = await get_png(att.id, schem, "iso")
    embed, file_obj = render_card(schem, filename, png)

    # Override the title / description if provided
    if title:
        embed.title = title[:TITLE_MAX]
    if description:
        embed.description = description[:DESC_MAX]
    embed.set_footer(text=embed.footer.text or "Schematic post")
    embed.timestamp = datetime.now(timezone.utc)

    sent = await channel.send(embed=embed, file=file_obj)

    post_doc = {
        "post_id": uuid.uuid4().hex[:10],
        "guild_id": str(guild_id),
        "channel_id": str(channel_id),
        "message_id": str(sent.id),
        "filename": filename,
        "title": embed.title or "",
        "size_xyz": list(schem.size),
        "blocks": int(sum(schem.counts.values())) if hasattr(schem, "counts") else 0,
        "posted_by": str(posted_by),
        "posted_at": time.time(),
    }
    await get_db()["schematic_posts"].insert_one(post_doc)
    return post_doc


class Schematics(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        self._poll.start()

    async def cog_unload(self):
        self._poll.cancel()

    @tasks.loop(seconds=4)
    async def _poll(self):
        """Pick up files uploaded from the dashboard's Schematics page."""
        try:
            batch = await models.take_pending_dashboard_tasks(limit=3, types=[SCHEMATIC_TASK])
        except Exception as e:  # noqa: BLE001
            logger.warning("schematic poll failed: %s", e)
            return
        for t in batch:
            payload = t.get("payload") or {}
            try:
                data = base64.b64decode(payload.get("data_b64") or "")
                channel_id = int(payload.get("channel_id") or 0)
                if not channel_id:
                    s = await get_schematic_settings(int(payload.get("guild_id") or 0))
                    channel_id = int(s.get("channel_id") or 0)
                if not channel_id:
                    raise RuntimeError("No schematic channel set.")
                post = await _post_schematic(
                    self.bot,
                    guild_id=int(payload.get("guild_id") or 0),
                    channel_id=channel_id,
                    filename=payload.get("filename") or "schematic.litematic",
                    data=data,
                    title=payload.get("title") or "",
                    description=payload.get("description") or "",
                    posted_by=payload.get("posted_by") or "dashboard",
                )
                result = f"Posted: {post.get('title') or post.get('filename')}"
                err = ""
            except Exception as e:  # noqa: BLE001
                logger.warning("schematic task failed: %s", e)
                result, err = "", f"{type(e).__name__}: {str(e)[:300]}"
            await get_db().dashboard_tasks.update_one(
                {"_id": t["_id"]},
                {"$set": {"result": result, "error": err,
                          "finished_at": datetime.now(timezone.utc), "done": True}},
            )

    @_poll.before_loop
    async def _before_poll(self):
        await self.bot.wait_until_ready()

    @commands.hybrid_command(name="schematic", description="Post a schematic render to the configured channel")
    @command_check()
    async def schematic_post(self, ctx: commands.Context, file: discord.Attachment,
                              title: str = "", description: str = ""):
        """`/schematic post file:<attachment> title:<optional> description:<optional>`"""
        settings = await get_schematic_settings(ctx.guild.id)
        if not settings.get("channel_id"):
            await ctx.send(embed=error_embed(
                "No schematic channel is set. Ask an admin to set one on the dashboard's Schematics page."
            ), ephemeral=True)
            return
        if not is_schematic_name(file.filename):
            await ctx.send(embed=error_embed(
                "That file isn't a .litematic, .schem or .nbt."
            ), ephemeral=True)
            return
        if file.size and file.size > MAX_FILE_BYTES:
            await ctx.send(embed=error_embed("That file is too big (max 25 MB)."), ephemeral=True)
            return
        # Allow role check (only the server owner always)
        if not is_guild_owner(ctx.author):
            allow = {str(r) for r in (settings.get("allow_role_ids") or [])}
            if not allow or not ({str(r.id) for r in ctx.author.roles} & allow):
                await ctx.send(embed=error_embed("You don't have the role to post schematics."), ephemeral=True)
                return
        await ctx.defer(ephemeral=True)
        try:
            data = await file.read()
            post = await _post_schematic(
                self.bot,
                guild_id=ctx.guild.id, channel_id=int(settings["channel_id"]),
                filename=file.filename, data=data,
                title=title or settings.get("default_title") or "",
                description=description,
                posted_by=str(ctx.author.id),
            )
        except LitematicError as e:
            await ctx.send(embed=error_embed(f"Couldn't parse the schematic: {e}"), ephemeral=True)
            return
        except Exception as e:  # noqa: BLE001
            logger.warning("schematic post failed: %s", e)
            await ctx.send(embed=error_embed(f"Failed to post: {type(e).__name__}: {str(e)[:200]}"), ephemeral=True)
            return
        channel = ctx.guild.get_channel(int(settings["channel_id"]))
        await ctx.send(embed=success_embed(
            f"Posted to {channel.mention if channel else 'the schematic channel'}."
        ), ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Schematics(bot))
