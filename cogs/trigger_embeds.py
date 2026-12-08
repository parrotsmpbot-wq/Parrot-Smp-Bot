"""
Trigger-word embeds.

Custom embeds that members can post by typing a trigger word, like "?media". The embeds are
made on the dashboard (Trigger Embeds page) and stored in the `trigger_embeds` collection:
  {guild_id, trigger, title, description, color, image_url, thumbnail_url, footer,
   allowed_role_id, image_file_id/image_file_name, thumb_file_id/thumb_file_name
   (uploaded images live in the GridFS bucket "trigger_embed_images")}
The trigger must be the FIRST word of the message. The bot answers with a reply.

Nothing here executes message content: it only matches the first word and replies.
"""
import asyncio
import io
import re
import time

import discord
from bson import ObjectId
from discord.ext import commands

from utils.log import get_logger
from utils.hierarchy import is_guild_owner
logger = get_logger(__name__)

CACHE_SECONDS = 30       # embeds are re-read from the database at most this often per server
COOLDOWN_SECONDS = 3     # the same trigger in the same channel can't be spammed


# :name: -> the server's custom emoji. Not matched: <:name:id> / <a:name:id> (already real emojis),
# and times like 10:30:45.
_EMOJI_RE = re.compile(r"(?<![<\w]):([A-Za-z0-9_]{2,32}):")


def render_emojis(text, guild) -> str:
    """Turn :name: into the server's custom emoji (animated too). Unknown names are left as typed."""
    if not text or guild is None or ":" not in text:
        return text or ""
    by_name = {}
    for em in getattr(guild, "emojis", ()):
        if getattr(em, "available", True):
            by_name.setdefault(em.name.lower(), str(em))
    if not by_name:
        return text
    return _EMOJI_RE.sub(lambda m: by_name.get(m.group(1).lower(), m.group(0)), text)


def build_embed(doc: dict, files: dict = None, guild=None) -> discord.Embed:
    """`files` = {"image": (name, bytes), "thumb": (name, bytes)} for uploaded images. An uploaded
    file is shown instead of the matching link; the caller must attach the same files."""
    files = files or {}
    # custom emojis work in the title and description (Discord doesn't render them in a footer)
    e = discord.Embed(title=render_emojis(doc.get("title"), guild)[:256] or None,
                      description=render_emojis(doc.get("description"), guild)[:4096] or None,
                      color=int(doc.get("color") or 0x5865F2))
    if "image" in files:
        e.set_image(url=f"attachment://{files['image'][0]}")
    elif doc.get("image_url"):
        e.set_image(url=doc["image_url"])
    if "thumb" in files:
        e.set_thumbnail(url=f"attachment://{files['thumb'][0]}")
    elif doc.get("thumbnail_url"):
        e.set_thumbnail(url=doc["thumbnail_url"])
    if doc.get("footer"):
        e.set_footer(text=doc["footer"])
    return e


class TriggerEmbeds(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._cache = {}        # guild_id -> (loaded_at, {trigger: doc})
        self._last_used = {}    # (guild_id, channel_id, trigger) -> time
        self._img_cache = {}    # GridFS file id -> bytes (ids change when an image is replaced)

    async def _load_files(self, doc: dict) -> dict:
        """Uploaded images of this embed that load fine: {"image": (name, bytes), "thumb": (name, bytes)}."""
        db = getattr(self.bot, "db", None)
        out = {}
        if db is None:
            return out
        bucket = None
        for kind in ("image", "thumb"):
            fid, name = doc.get(f"{kind}_file_id"), doc.get(f"{kind}_file_name")
            if not fid or not name:
                continue
            data = self._img_cache.get(fid)
            if data is None:
                try:
                    from motor.motor_asyncio import AsyncIOMotorGridFSBucket
                    bucket = bucket or AsyncIOMotorGridFSBucket(db, bucket_name="trigger_embed_images")
                    stream = await bucket.open_download_stream(ObjectId(fid))
                    data = await stream.read()
                except Exception as e:  # fall back to the link, never break the embed
                    logger.warning(f"trigger embed image couldn't be loaded: {e}")
                    continue
                if len(self._img_cache) > 40:
                    self._img_cache.clear()
                self._img_cache[fid] = data
            out[kind] = (name, data)
        return out

    async def _embeds_for(self, guild_id: int) -> dict:
        hit = self._cache.get(guild_id)
        if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[1]
        db = getattr(self.bot, "db", None)
        found = {}
        if db is not None:
            try:
                rows = [r async for r in db["trigger_embeds"].find({"guild_id": str(guild_id)})]
                found = {r["trigger"].lower(): r for r in rows}
            except Exception as e:
                logger.warning(f"trigger embeds: couldn't load for {guild_id}: {e}")
        self._cache[guild_id] = (time.monotonic(), found)
        return found

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None or not message.content:
            return
        word = message.content.split(None, 1)[0].lower()
        if len(word) < 2 or len(word) > 32:
            return
        doc = (await self._embeds_for(message.guild.id)).get(word)
        if not doc:
            return
        role_id = doc.get("allowed_role_id")
        if role_id and isinstance(message.author, discord.Member) \
                and not is_guild_owner(message.author) \
                and not any(str(r.id) == str(role_id) for r in message.author.roles):
            return
        key = (message.guild.id, message.channel.id, word)
        now = time.monotonic()
        if now - self._last_used.get(key, 0) < COOLDOWN_SECONDS:
            return
        self._last_used[key] = now
        try:
            files = await self._load_files(doc)
            kwargs = {"files": [discord.File(io.BytesIO(data), filename=name)
                                for name, data in files.values()]} if files else {}
            await message.reply(embed=build_embed(doc, files, message.guild), mention_author=False, **kwargs)
        except discord.HTTPException as e:
            logger.warning(f"trigger embed {word!r} failed in {message.guild.id}: {e}")


async def setup(bot):
    await bot.add_cog(TriggerEmbeds(bot))
