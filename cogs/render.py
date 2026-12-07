"""
Build-file rendering.

  /render file:<.litematic/.schem/.nbt>   posts a PUBLIC embed with an isometric preview + buttons
  build tickets                          every build file posted there (sent OR forwarded) is rendered

Buttons under the embed (each answers only to the person who clicked, privately):
  🧊 Isometric  ⬆️ Top  ◀️ Front  ▶️ Side      pictures
  📐 Dimensions   🎨 Colors   🧱 Materials      info

The buttons are persistent: on a click the bot re-fetches the build file from Discord (the embed's
own attachment for /render, the message it replied to in a ticket), so they keep working after a
restart.
"""
import asyncio
import io
import time
from collections import OrderedDict

import discord
from discord import app_commands
from discord.ext import commands

from utils.permissions import command_check
from utils import block_textures as bt
from utils import litematic_render as lr
from utils.litematic import (MAX_FILE_BYTES, LitematicError, Schematic, is_schematic_name,
                             litematic_attachments, parse_any)
from utils.embeds import error_embed
from utils.log import get_logger

logger = get_logger(__name__)

COLOR = 0x5865F2
CACHE_TTL = 30 * 60
_SCHEM: "OrderedDict[int, tuple]" = OrderedDict()      # attachment id -> (time, Schematic)
_PNG: "OrderedDict[tuple, bytes]" = OrderedDict()      # (attachment id, view) -> png bytes
_SEM = asyncio.Semaphore(2)                            # at most 2 heavy renders at once

VIEW_LABEL = {"iso": "🧊 Isometric", "top": "⬆️ Top", "front": "◀️ Front (from south)", "side": "▶️ Side (from east)"}


def _err(msg: str) -> discord.Embed:
    return error_embed(msg)


async def _run(fn, *args):
    async with _SEM:
        return await asyncio.to_thread(fn, *args)


def _cache_schem(key, schem):
    _SCHEM[key] = (time.time(), schem)
    _SCHEM.move_to_end(key)
    while len(_SCHEM) > 6:
        _SCHEM.popitem(last=False)


def _cache_png(key, view, png):
    _PNG[(key, view)] = png
    _PNG.move_to_end((key, view))
    while len(_PNG) > 12:
        _PNG.popitem(last=False)


async def load_schematic(att, data: bytes = None) -> Schematic:
    """Parsed schematic for an attachment (cached). Downloads missing block textures the first time."""
    hit = _SCHEM.get(att.id)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    if att.size and att.size > MAX_FILE_BYTES:
        raise LitematicError("That file is too big (max 25 MB).")
    if data is None:
        data = await att.read()
    schem = await _run(parse_any, data, att.filename)
    await bt.ensure_textures({schem.palette[i][0] for i in range(1, len(schem.palette)) if schem.counts[i]})
    _cache_schem(att.id, schem)
    return schem


async def get_png(key, schem: Schematic, view: str) -> bytes:
    png = _PNG.get((key, view))
    if png is None:
        png = await _run(lr.render_view, schem, view)
        _cache_png(key, view, png)
    return png


def _title(schem: Schematic, filename: str) -> str:
    return (schem.name.strip() or filename.rsplit(".", 1)[0])[:200]


def card(schem: Schematic, filename: str, preview: bytes):
    """The public embed (isometric preview) + its picture."""
    X, Y, Z = schem.size
    e = discord.Embed(title=f"🧱 {_title(schem, filename)}", color=COLOR,
                      description="Use the buttons to look at it from other sides or see the colours and materials. "
                                  "Only you can see what a button shows.")
    e.add_field(name="📐 Size", value=f"{X} × {Y} × {Z}")
    e.add_field(name="🧱 Blocks", value=f"{schem.total_blocks:,}")
    e.add_field(name="🧩 Block types", value=f"{len(schem.materials):,}")
    if schem.author:
        e.add_field(name="✍️ Author", value=schem.author[:100])
    e.set_image(url="attachment://preview.png")
    e.set_footer(text=filename[:100])
    return e, discord.File(io.BytesIO(preview), filename="preview.png")


async def find_source(message: discord.Message):
    """The build file behind a rendered embed: its own attachment, else the message it replied to."""
    atts = litematic_attachments(message)
    if atts:
        return atts[0]
    ref = message.reference
    if ref and ref.message_id:
        try:
            src = ref.resolved if isinstance(ref.resolved, discord.Message) else \
                await message.channel.fetch_message(ref.message_id)
            atts = litematic_attachments(src)
            if atts:
                return atts[0]
        except discord.HTTPException:
            pass
    return None


# ---------------------------------------------------------------------------
# materials pager
# ---------------------------------------------------------------------------

class MaterialsPager(discord.ui.View):
    PER = 20

    def __init__(self, schem: Schematic, filename: str):
        super().__init__(timeout=600)
        self.lines = lr.materials_lines(schem)
        self.pages = max(1, (len(self.lines) + self.PER - 1) // self.PER)
        self.page = 0
        self.title = f"🧱 Materials — {_title(schem, filename)}"
        self.total = sum(schem.materials.values())
        self._sync()

    def embed(self) -> discord.Embed:
        chunk = self.lines[self.page * self.PER:(self.page + 1) * self.PER]
        e = discord.Embed(title=self.title[:256], color=COLOR,
                          description="\n".join(f"`{self.page * self.PER + i + 1:>2}.` {ln}"
                                                for i, ln in enumerate(chunk))
                                      or "No blocks.")
        e.set_footer(text=f"Page {self.page + 1}/{self.pages} · {len(self.lines)} items · {self.total:,} total")
        return e

    def _sync(self):
        self.prev.disabled = self.page <= 0
        self.next.disabled = self.page >= self.pages - 1

    @discord.ui.button(label="Previous", emoji="◀️", style=discord.ButtonStyle.secondary)
    async def prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page -= 1
        self._sync()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Next", emoji="▶️", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page += 1
        self._sync()
        await interaction.response.edit_message(embed=self.embed(), view=self)


# ---------------------------------------------------------------------------
# the buttons under the public embed
# ---------------------------------------------------------------------------

class LitematicView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _click(self, interaction: discord.Interaction, action: str):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            att = await find_source(interaction.message)
            if att is None:
                return await interaction.followup.send(embed=_err(
                    "I can't find the original build file any more (the message was deleted). "
                    "Run `/render` with the file again."), ephemeral=True)
            schem = await load_schematic(att)
            if action in lr.VIEWS or action == "colors":
                view = "palette" if action == "colors" else action
                png = await get_png(att.id, schem, view)
                fname = f"{view}.png"
                e = discord.Embed(color=COLOR, title=(VIEW_LABEL.get(action) or "🎨 Colors")
                                  + f" — {_title(schem, att.filename)}"[:240])
                if action == "colors":
                    e.description = "The main colours of the build and how much of it each one covers."
                e.set_image(url=f"attachment://{fname}")
                return await interaction.followup.send(
                    embed=e, file=discord.File(io.BytesIO(png), filename=fname), ephemeral=True)
            if action == "dims":
                return await interaction.followup.send(embed=self._dims(schem, att.filename), ephemeral=True)
            if action == "mats":
                pager = MaterialsPager(schem, att.filename)
                return await interaction.followup.send(embed=pager.embed(), view=pager, ephemeral=True)
        except LitematicError as e:
            await interaction.followup.send(embed=_err(str(e)), ephemeral=True)
        except Exception as e:
            logger.error(f"build-file button {action}: {e}", exc_info=True)
            await interaction.followup.send(embed=_err("Something went wrong while rendering that. Try again."),
                                            ephemeral=True)

    @staticmethod
    def _dims(s: Schematic, filename: str) -> discord.Embed:
        X, Y, Z = s.size
        e = discord.Embed(title=f"📐 Dimensions — {_title(s, filename)}"[:256], color=COLOR)
        e.add_field(name="Width (X)", value=f"{X}")
        e.add_field(name="Height (Y)", value=f"{Y}")
        e.add_field(name="Length (Z)", value=f"{Z}")
        e.add_field(name="Blocks", value=f"{s.total_blocks:,}")
        e.add_field(name="Bounding box", value=f"{s.volume:,}")
        e.add_field(name="Filled", value=f"{100 * s.total_blocks / max(s.volume, 1):.1f}%")
        e.add_field(name="Chunks", value=f"{-(-X // 16)} × {-(-Z // 16)}")
        e.add_field(name="Block types", value=f"{len(s.materials):,}")
        e.add_field(name="Regions", value=f"{s.regions}")
        foot = f"{filename} · {s.file_size / 1024:.0f} KB"
        if s.data_version:
            foot += f" · data version {s.data_version}"
        e.set_footer(text=foot[:200])
        return e

    @discord.ui.button(label="Isometric", emoji="🧊", style=discord.ButtonStyle.primary, custom_id="litematic:iso", row=0)
    async def b_iso(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._click(interaction, "iso")

    @discord.ui.button(label="Top", emoji="⬆️", style=discord.ButtonStyle.secondary, custom_id="litematic:top", row=0)
    async def b_top(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._click(interaction, "top")

    @discord.ui.button(label="Front", emoji="◀️", style=discord.ButtonStyle.secondary, custom_id="litematic:front", row=0)
    async def b_front(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._click(interaction, "front")

    @discord.ui.button(label="Side", emoji="▶️", style=discord.ButtonStyle.secondary, custom_id="litematic:side", row=0)
    async def b_side(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._click(interaction, "side")

    @discord.ui.button(label="Dimensions", emoji="📐", style=discord.ButtonStyle.success, custom_id="litematic:dims", row=1)
    async def b_dims(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._click(interaction, "dims")

    @discord.ui.button(label="Colors", emoji="🎨", style=discord.ButtonStyle.success, custom_id="litematic:colors", row=1)
    async def b_colors(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._click(interaction, "colors")

    @discord.ui.button(label="Materials", emoji="🧱", style=discord.ButtonStyle.success, custom_id="litematic:mats", row=1)
    async def b_mats(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._click(interaction, "mats")


# ---------------------------------------------------------------------------
# cog
# ---------------------------------------------------------------------------

class Render(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_view(LitematicView())

    @commands.hybrid_command(name="render",
                             description="Render a .litematic, .schem or .nbt: preview, views, colours, materials")
    @command_check()
    async def render(self, ctx: commands.Context, file: discord.Attachment):
        if not is_schematic_name(file.filename):
            return await ctx.send(embed=_err("Please choose a `.litematic`, `.schem` or `.nbt` file."))
        if file.size > MAX_FILE_BYTES:
            return await ctx.send(embed=_err("That file is too big (max 25 MB)."))
        if ctx.interaction is not None:
            await ctx.defer()                                       # public
        try:
            data = await file.read()
            schem = await load_schematic(file, data)
            preview = await get_png(file.id, schem, "iso")
            embed, pic = card(schem, file.filename, preview)
            files = [pic]
            limit = ctx.guild.filesize_limit if ctx.guild else 10 * 1024 * 1024
            if len(data) + len(preview) < limit * 0.9:                # keep the file on the embed so the
                files.append(discord.File(io.BytesIO(data), filename=file.filename))  # buttons survive restarts
            msg = await ctx.send(embed=embed, view=LitematicView(), files=files)
            for a in litematic_attachments(msg):                     # warm the cache for the first click
                from_cache = _SCHEM.get(file.id)
                if from_cache:
                    _cache_schem(a.id, from_cache[1])
                _cache_png(a.id, "iso", preview)
        except LitematicError as e:
            await ctx.send(embed=_err(str(e)))
        except Exception as e:
            logger.error(f"/render failed: {e}", exc_info=True)
            await ctx.send(embed=_err("Couldn't render that file. Is it a valid `.litematic`, `.schem` or `.nbt`?"))

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Build tickets: render every build file posted there (normal upload or forward)."""
        if message.author.bot or message.guild is None:
            return
        files = litematic_attachments(message)
        if not files:
            return
        db = getattr(self.bot, "db", None)
        if db is None:
            return
        try:
            doc = await asyncio.to_thread(lambda: db["build_tickets"].find_one(
                {"channel_id": str(message.channel.id), "status": "open"}))
        except Exception as e:
            logger.warning(f"auto-render ticket lookup: {e}")
            return
        if not doc:
            return
        asyncio.create_task(self._auto_render(message, files))

    async def _auto_render(self, message: discord.Message, files: list):
        att = files[0]
        try:
            async with message.channel.typing():
                schem = await load_schematic(att)
                preview = await get_png(att.id, schem, "iso")
            embed, pic = card(schem, att.filename, preview)
            if len(files) > 1:
                embed.description = (f"Rendered the first file only. Use `/render` for the other {len(files) - 1}.\n\n"
                                     + embed.description)
            await message.reply(embed=embed, view=LitematicView(), file=pic, mention_author=False)
        except LitematicError as e:
            await message.reply(embed=_err(f"Couldn't render `{att.filename}`: {e}"), mention_author=False)
        except Exception as e:
            logger.error(f"auto-render failed: {e}", exc_info=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Render(bot))
