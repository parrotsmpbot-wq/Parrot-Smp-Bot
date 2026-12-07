"""
Status roles: a server can have SEVERAL entries. Each entry = one role + what earns it, and has its own
two live embeds (who has it / who removed it) that update themselves.

What earns an entry's role is its `mode`: "status" (custom status contains the text), "tag" (member shows
the chosen server tag), or "either". The roles, text and tag are set ONLY on the dashboard (Status Roles
page: add, edit, enable/disable, delete). The dashboard saves with pending=True and the refresher applies
it within a minute. Tag value: a tag text like PXL, a server ID, or empty = this server's own tag.

  /statusrole active [entry] [channel]    posts the LIVE "has it" embed for an entry
  /statusrole removed [entry] [channel]   posts the "removed it" embed for an entry

Needs the Presence Intent (Privileged Gateway Intents -> Presence Intent ON in the Developer
Portal, and intents.presences is enabled in main.py).

A member who is offline/invisible shows no status to bots, so that is NOT treated as a removal:
they are re-checked when they come online again.
Collections: status_role_settings {_id: guild_id, entries: [{id, name, role_id, mode, text, tag, enabled,
active:{channel_id,message_id}, removed:{...}}]}, status_role_members {guild_id, entry_id, user_id, ...}.
"""
import asyncio
import typing
from collections import defaultdict
from datetime import datetime, timezone

import discord
from discord.ext import commands, tasks

from utils.permissions import command_check
from utils.embeds import error_embed, base_embed, info_embed
from utils.autocomplete import safe_autocomplete
from utils import status_role as sr
from utils.log import get_logger

logger = get_logger(__name__)
REFRESH_EVERY_TICKS = 5            # the loop runs every minute; embeds are re-drawn at least every 5 minutes
REMOVED_SHOWN = 30


def custom_status_text(member: discord.Member) -> str:
    for a in member.activities or ():
        if isinstance(a, discord.CustomActivity):
            return (a.name or getattr(a, "state", None) or "").strip()
    return ""


def member_primary_guild(member: discord.Member):
    """discord.py >= 2.6 exposes the server tag as User.primary_guild; Member forwards it.
    Older versions: None."""
    pg = getattr(member, "primary_guild", None)
    if pg is None:
        pg = getattr(getattr(member, "_user", None), "primary_guild", None)
    return pg


def tag_key(member: discord.Member):
    pg = member_primary_guild(member)
    return None if pg is None else (getattr(pg, "id", None), getattr(pg, "tag", None),
                                    getattr(pg, "identity_enabled", None))


def wears_tag(member: discord.Member, wanted) -> bool:
    return sr.tag_matches(member_primary_guild(member), wanted, member.guild.id)


class StatusRoles(commands.Cog):
    @commands.hybrid_group(name="statusrole", description="Role + live embeds for members with a status",
                           invoke_without_command=True)
    async def group(self, ctx: commands.Context):
        if ctx.invoked_subcommand is None:
            await ctx.send(embed=info_embed(
                "Use `/statusrole active` or `/statusrole removed` to post the live embed of a status role. "
                "Roles, text and tags are set on the dashboard's **Status Roles** page."))

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._cfg: dict = {}                        # guild_id -> [enabled, usable entries] (cached; presence events are frequent)
        self._locks = defaultdict(asyncio.Lock)
        self._dirty: set = set()
        self._tick = 0
        self._startup_task = None

    # ── lifecycle ───────────────────────────────────────────────────────────────
    def _db(self):
        return getattr(self.bot, "db", None)

    async def cog_load(self):
        db = self._db()
        if db is None:
            logger.warning("status_role: no database, cog idle")
            return
        try:
            try:
                await db["status_role_members"].drop_index("guild_id_1_user_id_1")   # old: one role per member
            except Exception:
                pass
            await db["status_role_members"].create_index(
                [("guild_id", 1), ("entry_id", 1), ("user_id", 1)], unique=True)
        except Exception as e:
            logger.warning("status_role: index failed: %s", e)
        self._startup_task = asyncio.create_task(self._startup())

    async def cog_unload(self):
        self.refresher.cancel()
        if self._startup_task:
            self._startup_task.cancel()

    async def _entries_of(self, doc: dict) -> list:
        """All entries of a settings doc; migrates the old single-role settings (and their member records)."""
        legacy = sr.legacy_to_entries(doc)
        if legacy is not None:
            db = self._db()
            await db["status_role_settings"].update_one(
                {"_id": doc["_id"]}, {"$set": {"entries": legacy}, "$unset": {k: "" for k in sr.LEGACY_KEYS}})
            await db["status_role_members"].update_many(
                {"guild_id": str(doc["_id"]), "entry_id": {"$exists": False}}, {"$set": {"entry_id": "default"}})
            return legacy
        return doc.get("entries") or []

    async def _load_guild(self, doc: dict):
        gid = int(doc["_id"])
        usable = [e for e in await self._entries_of(doc) if sr.entry_loadable(e)]
        if usable:
            self._cfg[gid] = usable
        else:
            self._cfg.pop(gid, None)
        return usable

    async def _startup(self):
        await self.bot.wait_until_ready()
        db = self._db()
        try:
            docs = [d async for d in db["status_role_settings"].find({})]
        except Exception as e:
            logger.warning("status_role: load settings failed: %s", e)
            return
        for d in docs:
            await self._load_guild(d)
        for gid in list(self._cfg):
            guild = self.bot.get_guild(gid)
            if guild:
                await self._sync_guild(guild)
                self._dirty.add(gid)
        if not self.refresher.is_running():
            self.refresher.start()

    # ── core: one member ───────────────────────────────────────────────────────
    async def _set_role(self, member: discord.Member, role_id, add: bool):
        role = member.guild.get_role(int(role_id)) if role_id else None
        if role is None or (role in member.roles) == add:
            return
        try:
            if add:
                await member.add_roles(role, reason="Status role: has the required status")
            else:
                await member.remove_roles(role, reason="Status role: removed the required status")
        except (discord.Forbidden, discord.HTTPException) as e:
            logger.warning("status_role: couldn't %s role %s on %s: %s",
                           "add" if add else "remove", role.id, member.id, e)

    async def _handle_member(self, member: discord.Member):
        entries = self._cfg.get(member.guild.id)
        if not entries or self._db() is None or member.bot:
            return
        for entry in entries:
            await self._handle_entry(member, entry)

    async def _handle_entry(self, member: discord.Member, entry: dict):
        db = self._db()
        mode = sr.normalize_mode(entry.get("mode"))
        status_known = member.status != discord.Status.offline
        has = sr.decide(mode, status_known,
                        sr.status_matches(custom_status_text(member), entry.get("text")) if sr.uses_status(mode) else False,
                        wears_tag(member, entry.get("tag")) if sr.uses_tag(mode) else False)
        if has is None:                                    # offline + status mode: can't see it, leave as is
            return
        key = {"guild_id": str(member.guild.id), "entry_id": entry["id"], "user_id": str(member.id)}
        now = datetime.now(timezone.utc)
        async with self._locks[member.guild.id]:
            try:
                rec = await db["status_role_members"].find_one(key)
                active = bool(rec and rec.get("status") == "active")
                if has and not active:
                    await db["status_role_members"].update_one(
                        key,
                        {"$set": {"status": "active", "since": now, "name": member.display_name},
                         "$unset": {"removed_at": "", "duration_seconds": ""}}, True)
                    self._dirty.add(member.guild.id)
                elif not has and active:
                    dur = (now - sr.as_utc(rec["since"])).total_seconds()
                    await db["status_role_members"].update_one(
                        key,
                        {"$set": {"status": "removed", "removed_at": now, "duration_seconds": dur,
                                  "name": member.display_name}})
                    self._dirty.add(member.guild.id)
                if has or active:
                    await self._set_role(member, entry["role_id"], add=has)
            except Exception as e:
                logger.warning("status_role: handling %s failed: %s", member.id, e)

    async def _sync_guild(self, guild: discord.Guild):
        """Catch up after a restart: check every member who is online right now."""
        entries = self._cfg.get(guild.id) or []
        any_tag = any(sr.uses_tag(e.get("mode")) for e in entries)
        for m in list(guild.members):
            # the server tag is visible even when offline; the custom status only while online
            if not m.bot and (any_tag or m.status != discord.Status.offline):
                await self._handle_member(m)
        db = self._db()
        try:   # holders who left the server while the bot was down
            docs = [d async for d in db["status_role_members"].find(
                {"guild_id": str(guild.id), "status": "active"})]
        except Exception:
            return
        for d in docs:
            if guild.get_member(int(d["user_id"])) is None:
                await self._end_for_leaver(guild.id, d)

    async def _end_for_leaver(self, guild_id: int, rec: dict):
        now = datetime.now(timezone.utc)
        dur = (now - sr.as_utc(rec["since"])).total_seconds()
        await self._db()["status_role_members"].update_one(
            {"_id": rec["_id"]},
            {"$set": {"status": "removed", "removed_at": now, "duration_seconds": dur}})
        self._dirty.add(guild_id)

    # ── events ────────────────────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_presence_update(self, before: discord.Member, after: discord.Member):
        entries = self._cfg.get(after.guild.id)
        if not entries or after.bot or not any(sr.uses_status(e.get("mode")) for e in entries):
            return
        if after.status == discord.Status.offline:          # offline hides the status: not a removal
            return
        came_online = before.status == discord.Status.offline
        if not came_online and custom_status_text(before) == custom_status_text(after):
            return                                          # cheap exit: nothing about the status changed
        await self._handle_member(after)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        """Server-tag changes arrive here (GUILD_MEMBER_UPDATE carries the user's primary_guild)."""
        entries = self._cfg.get(after.guild.id)
        if not entries or after.bot or not any(sr.uses_tag(e.get("mode")) for e in entries):
            return
        if tag_key(before) != tag_key(after):
            await self._handle_member(after)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        entries = self._cfg.get(member.guild.id)
        if entries and not member.bot and any(sr.uses_tag(e.get("mode")) for e in entries):
            await self._handle_member(member)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        db = self._db()
        if member.guild.id not in self._cfg or db is None:
            return
        recs = [d async for d in db["status_role_members"].find(
            {"guild_id": str(member.guild.id), "user_id": str(member.id), "status": "active"})]
        for rec in recs:
            await self._end_for_leaver(member.guild.id, rec)

    # ── embeds ───────────────────────────────────────────────────────────────
    async def _active_embed(self, guild: discord.Guild, entry: dict) -> discord.Embed:
        rows = [d async for d in self._db()["status_role_members"].find(
            {"guild_id": str(guild.id), "entry_id": entry["id"], "status": "active"}, {"user_id": 1, "since": 1})]
        mode = sr.normalize_mode(entry.get("mode"))
        tag = (entry.get("tag") or "").strip()
        tag_what = f"Wears the {tag} server tag" if tag else "Wears this server's tag"
        e = discord.Embed(title=f"🟢 {entry.get('name') or 'Status role'} — has {sr.mode_label(mode)} ({len(rows)})",
                          description=sr.active_description(rows), color=0x57F287,
                          timestamp=datetime.now(timezone.utc))
        what = {"status": f"Status contains: {entry.get('text', '?')}", "tag": tag_what,
                "either": f"Status contains: {entry.get('text', '?')} or {tag_what.lower()}"}[mode]
        e.set_footer(text=f"{what} · updates automatically")
        return e

    async def _removed_embed(self, guild: discord.Guild, entry: dict) -> discord.Embed:
        rows = [d async for d in self._db()["status_role_members"].find(
            {"guild_id": str(guild.id), "entry_id": entry["id"], "status": "removed"},
            {"user_id": 1, "removed_at": 1, "duration_seconds": 1}).sort("removed_at", -1).limit(REMOVED_SHOWN)]
        label = sr.mode_label(entry.get("mode"))
        e = discord.Embed(title=f"🔴 {entry.get('name') or 'Status role'} — removed {label}",
                          description=sr.removed_description(rows), color=0xED4245,
                          timestamp=datetime.now(timezone.utc))
        e.set_footer(text=f"Latest {REMOVED_SHOWN} · shows how long they had it · updates automatically")
        return e

    async def _save_ref(self, guild_id: int, entry: dict, slot: str, ref: dict):
        """Remember where an entry's live embed was posted (only this one field, so dashboard edits are never overwritten)."""
        entry[slot] = ref
        await self._db()["status_role_settings"].update_one(
            {"_id": str(guild_id)}, {"$set": {f"entries.$[e].{slot}": ref}},
            array_filters=[{"e.id": entry["id"]}])

    async def _edit(self, guild: discord.Guild, entry: dict, slot: str, embed: discord.Embed):
        ref = entry.get(slot) or {}
        if not ref.get("channel_id") or not ref.get("message_id"):
            return
        channel = guild.get_channel(int(ref["channel_id"]))
        try:
            msg = await channel.fetch_message(int(ref["message_id"])) if channel else None
            if msg:
                await msg.edit(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.NotFound:
            await self._save_ref(guild.id, entry, slot, {})
        except (discord.Forbidden, discord.HTTPException) as e:
            logger.warning("status_role: couldn't edit %s embed: %s", slot, e)

    async def _apply_pending(self):
        """The dashboard saves settings with pending=True: apply them within a minute."""
        db = self._db()
        try:
            docs = [d async for d in db["status_role_settings"].find({"pending": True})]
        except Exception:
            return
        for d in docs:
            gid = int(d["_id"])
            await db["status_role_settings"].update_one({"_id": d["_id"]}, {"$set": {"pending": False}})
            if not await self._load_guild(d):
                continue
            guild = self.bot.get_guild(gid)
            if guild:
                await self._sync_guild(guild)
                self._dirty.add(gid)

    @tasks.loop(minutes=1)
    async def refresher(self):
        await self._apply_pending()
        self._tick = (self._tick + 1) % REFRESH_EVERY_TICKS
        if self._tick:
            return
        dirty, self._dirty = self._dirty, set()
        for gid in dirty:
            guild = self.bot.get_guild(gid)
            if not guild or gid not in self._cfg:
                continue
            for entry in list(self._cfg[gid]):
                await self._edit(guild, entry, "active", await self._active_embed(guild, entry))
                await self._edit(guild, entry, "removed", await self._removed_embed(guild, entry))

    @refresher.before_loop
    async def _before_refresher(self):
        await self.bot.wait_until_ready()

    # ── commands (embeds only; roles/text/tags are set on the dashboard) ─────────
    def _pick_entry(self, guild_id: int, wanted: typing.Optional[str]):
        """-> (entry, error text). `wanted` = entry id or name; empty works when there is only one."""
        entries = self._cfg.get(guild_id) or []
        if not entries:
            return None, "No status role is set up. Add one on the dashboard's **Status Roles** page."
        if wanted:
            w = wanted.strip().casefold()
            for e in entries:
                if e["id"] == wanted or (e.get("name") or "").casefold() == w:
                    return e, None
            return None, "I can't find that status role (it may be disabled). Pick one from the list."
        if len(entries) == 1:
            return entries[0], None
        return None, "You have several status roles. Pick one in the `entry` option."

    async def _entry_ac(self, interaction: discord.Interaction, current: str):
        cur = (current or "").casefold()
        return [discord.app_commands.Choice(name=(e.get("name") or "Status role")[:100], value=e["id"])
                for e in self._cfg.get(interaction.guild_id, []) if cur in (e.get("name") or "").casefold()][:25]

    @group.command(name="active", description="Post the live 'has the status/tag' embed of a status role")
    @command_check()
    async def statusrole_active(self, ctx: commands.Context, entry: typing.Optional[str] = None,
                                channel: typing.Optional[discord.TextChannel] = None):
        if ctx.guild is None:
            await ctx.send(embed=error_embed("This only works in a server."))
            return
        picked, err = self._pick_entry(ctx.guild.id, entry)
        if err:
            await ctx.send(embed=error_embed(err))
            return
        if ctx.interaction is not None:
            await ctx.defer()
        channel = channel or ctx.channel
        try:
            msg = await channel.send(embed=await self._active_embed(ctx.guild, picked))
        except (discord.Forbidden, discord.HTTPException) as e:
            await ctx.send(embed=error_embed(f"I couldn't post the embed in {channel.mention}: {e}"))
            return
        await self._save_ref(ctx.guild.id, picked, "active",
                             {"channel_id": str(channel.id), "message_id": str(msg.id)})
        await self._sync_guild(ctx.guild)
        self._dirty.add(ctx.guild.id)
        if ctx.interaction is not None:
            await ctx.followup.send(embed=base_embed(
                description=f"Posted in {channel.mention}; it updates itself."), ephemeral=True)

    @group.command(name="removed", description="Post the live 'removed the status/tag' embed of a status role")
    @command_check()
    async def statusrole_removed(self, ctx: commands.Context, entry: typing.Optional[str] = None,
                                 channel: typing.Optional[discord.TextChannel] = None):
        if ctx.guild is None:
            await ctx.send(embed=error_embed("This only works in a server."))
            return
        picked, err = self._pick_entry(ctx.guild.id, entry)
        if err:
            await ctx.send(embed=error_embed(err))
            return
        if ctx.interaction is not None:
            await ctx.defer()
        channel = channel or ctx.channel
        try:
            msg = await channel.send(embed=await self._removed_embed(ctx.guild, picked))
        except (discord.Forbidden, discord.HTTPException) as e:
            await ctx.send(embed=error_embed(f"I couldn't post the embed in {channel.mention}: {e}"))
            return
        await self._save_ref(ctx.guild.id, picked, "removed",
                             {"channel_id": str(channel.id), "message_id": str(msg.id)})
        self._dirty.add(ctx.guild.id)
        if ctx.interaction is not None:
            await ctx.followup.send(embed=base_embed(
                description=f"Posted in {channel.mention}; it updates itself every few minutes."), ephemeral=True)

    @statusrole_active.autocomplete("entry")
    @safe_autocomplete
    async def _active_entry_ac(self, interaction: discord.Interaction, current: str):
        return await self._entry_ac(interaction, current)

    @statusrole_removed.autocomplete("entry")
    @safe_autocomplete
    async def _removed_entry_ac(self, interaction: discord.Interaction, current: str):
        return await self._entry_ac(interaction, current)


async def setup(bot: commands.Bot):
    await bot.add_cog(StatusRoles(bot))
