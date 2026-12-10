"""
Schematic auto-posting for staff (ported from Donut Network Railway).

Staff forward (or post) a message with a schematic file, photos and text into a *forward channel*.
The bot finds the title and creator, renames the file and posts one plain-text message in the paired
*post channel*. Every schematic is a numbered record that can be edited or deleted on the dashboard.

Collections (shared with app.py):
  schematic_settings  {_id: guild_id, pairs: [{id, forward_channel_id, post_channel_id, header, title_format,
                       creator_format, description, filename_format}]}
  schematics          {guild_id, number, pair_id, title, creator, description|None, filename, post_channel_id,
                       post_message_id, source_message_id, status: posting|posted, created_at, edited_at,
                       points, awarded_to, awarded_name}   (points: see utils/schematic_points.py)
                      unique: (guild_id, number) and (guild_id, source_message_id)
  schematic_counters  {_id: guild_id, last}      highest number handed out; only ever grows
  schematic_jobs      dashboard -> bot queue: op add | edit | delete | reset_points,
                       status queued|working|done|error
  schematic_files     GridFS: files uploaded on the dashboard "Add new" form (removed after the job)

Commands: /schematic leaderboard | edit | delete  (staff: the server owner or the dashboard role)
This cog uses the synchronous PyMongo database (utils/sync_db.py) through asyncio.to_thread, like the Build Service.
"""
import asyncio
import io
import logging
import re
import typing
import uuid
from datetime import datetime, timedelta, timezone

import aiohttp
import discord
from discord.ext import commands, tasks
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from utils import schematic_parse as sp
from utils import schematic_points as spts
from utils.embeds import base_embed, error_embed
from utils.hierarchy import is_guild_owner
from utils.log import get_logger
from utils.permissions import command_check
from utils.sync_db import get_sync_db

logger = get_logger(__name__)

MAX_FILES = 10                      # Discord: attachments per message
_PAIR_TTL = 15                      # seconds a guild's pairs stay cached
_LOCKS: dict = {}
_pairs_cache: dict = {}   # guild_id -> (expires, whole schematic_settings doc)


class NumberTaken(Exception):
    pass


def _lock(guild_id) -> asyncio.Lock:
    return _LOCKS.setdefault(str(guild_id), asyncio.Lock())


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ── database helpers (sync pymongo; call through asyncio.to_thread) ──────────
def load_settings(db, guild_id) -> dict:
    return db["schematic_settings"].find_one({"_id": str(guild_id)}) or {}


def load_pairs(db, guild_id) -> list:
    return list(load_settings(db, guild_id).get("pairs") or [])


def ensure_indexes(db):
    col = db["schematics"]
    for keys, name in (([("guild_id", 1), ("number", 1)], "guild_number_uq"),
                       ([("guild_id", 1), ("source_message_id", 1)], "guild_source_uq")):
        try:
            col.create_index(keys, unique=True, name=name)
        except Exception as e:  # noqa: BLE001 - old records may clash; the cog still works without the index
            logger.warning(f"schematics: could not create index {name}: {e}")
    db["schematic_jobs"].create_index([("status", 1), ("created_at", 1)], name="jobs_status")


def migrate_legacy(db) -> int:
    """The previous registry kept `forward_channel_ids` + `post_channel_id` and a `seq` counter.
    Turn that into channel pairs and carry the counter over, once. Returns servers changed."""
    changed = 0
    for doc in db["schematic_settings"].find({}):
        gid = str(doc["_id"])
        if doc.get("seq"):
            db["schematic_counters"].update_one({"_id": gid}, {"$max": {"last": int(doc["seq"])}}, upsert=True)
        if doc.get("pairs") is None and doc.get("forward_channel_ids") and str(doc.get("post_channel_id") or "").isdigit():
            pairs = [{"id": uuid.uuid4().hex[:10], "points": None, "header_position": "above", "show_sn": True,
                      "poster_format": "", "forward_channel_id": str(c), "post_channel_id": str(doc["post_channel_id"]),
                      "header": "", "title_format": "", "creator_format": "", "description": "", "filename_format": ""}
                     for c in doc["forward_channel_ids"] if str(c).isdigit() and str(c) != str(doc["post_channel_id"])]
            if pairs:
                db["schematic_settings"].update_one({"_id": doc["_id"]}, {"$set": {"pairs": pairs}})
                changed += 1
    return changed


def reserve_record(db, guild_id, base_doc: dict, sn):
    """Insert the record (status 'posting') and return its number.
    Explicit sn: must be free. No sn: the counter hands out the next free number (never reused)."""
    col, counters = db["schematics"], db["schematic_counters"]
    gid = str(guild_id)
    if col.find_one({"guild_id": gid, "source_message_id": base_doc["source_message_id"]}, {"_id": 1}):
        raise DuplicateKeyError("source already processed")
    if sn is not None:
        try:
            col.insert_one(dict(base_doc, number=int(sn)))
        except DuplicateKeyError:
            raise NumberTaken(int(sn))
        counters.update_one({"_id": gid}, {"$max": {"last": int(sn)}}, upsert=True)
        return int(sn)
    for _ in range(200):
        c = counters.find_one_and_update({"_id": gid}, {"$inc": {"last": 1}}, upsert=True,
                                         return_document=ReturnDocument.AFTER)
        n = int(c["last"])
        try:
            col.insert_one(dict(base_doc, number=n))
            return n
        except DuplicateKeyError:
            continue
    raise RuntimeError("could not find a free schematic number")


def _may_manage(member, settings: dict) -> bool:
    """The server owner or the role picked on the dashboard. Administrator / Manage Server are not a bypass
    (same rule as the rest of this bot)."""
    return spts.may_manage(settings, [r.id for r in member.roles], False, False, is_guild_owner(member))


async def _download(att) -> bytes:
    try:
        return await att.read()
    except Exception:  # noqa: BLE001 - fall back to the CDN url
        async with aiohttp.ClientSession() as s:
            async with s.get(att.url) as r:
                r.raise_for_status()
                return await r.read()


def _guild_emojis(guild: discord.Guild) -> list:
    return [(e.name, e.id, e.animated) for e in guild.emojis]


def _is_image(att) -> bool:
    ct = (getattr(att, "content_type", None) or "").lower()
    return ct.startswith("image/") or att.filename.lower().endswith(sp.IMAGE_EXTS)


class Schematics(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # ── lifecycle ────────────────────────────────────────────────────────────
    async def cog_load(self):
        db = self.db
        if db is None:
            logger.warning("schematics: no database, cog idle")
            return
        try:
            await asyncio.to_thread(ensure_indexes, db)
            migrated = await asyncio.to_thread(migrate_legacy, db)
            if migrated:
                logger.info(f"schematics: carried over the old watch/post channel setup of {migrated} server(s)")
            # a crash in the middle of a post leaves a 'posting' record without a message: drop it
            cutoff = _utcnow() - timedelta(minutes=2)
            n = await asyncio.to_thread(lambda: db["schematics"].delete_many(
                {"status": "posting", "created_at": {"$lt": cutoff}}).deleted_count)
            if n:
                logger.info(f"schematics: removed {n} unfinished record(s) after restart")
            await asyncio.to_thread(lambda: db["schematic_jobs"].update_many(
                {"status": "working"}, {"$set": {"status": "error", "result": "The bot restarted during this job. Try again.",
                                                  "finished_at": _utcnow()}}))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"schematics setup failed: {e}", exc_info=True)
        self.process_jobs.start()

    async def cog_unload(self):
        self.process_jobs.cancel()

    @property
    def db(self):
        try:
            return get_sync_db()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"schematics: no sync database: {e}")
            return None

    async def _settings(self, guild_id) -> dict:
        now = asyncio.get_running_loop().time()
        hit = _pairs_cache.get(guild_id)
        if hit and hit[0] > now:
            return hit[1]
        settings = await asyncio.to_thread(load_settings, self.db, guild_id)
        _pairs_cache[guild_id] = (now + _PAIR_TTL, settings)
        return settings

    async def _pairs(self, guild_id) -> list:
        return list((await self._settings(guild_id)).get("pairs") or [])

    # ── forward channel listener ─────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if self.db is None or message.guild is None or message.author.bot:
            return
        try:
            pairs = await self._pairs(message.guild.id)
            pair = next((p for p in pairs if str(p.get("forward_channel_id")) == str(message.channel.id)), None)
            if pair is None:
                return
            atts, text = self._collect(message)
            if not any(sp.file_ext(a.filename) for a in atts):
                return                                   # no schematic: normal chat in that channel
            settings = await self._settings(message.guild.id)
            if not await self._is_staff(message.author, settings):
                return
            async with _lock(message.guild.id):
                await self._handle_message(message, pair, atts, text, settings)
        except Exception as e:  # noqa: BLE001 - never let the listener die
            logger.error(f"schematics on_message failed: {e}", exc_info=True)
            await self._reply(message, f"❌ Something went wrong: `{type(e).__name__}`. Nothing was posted.")

    async def _is_staff(self, member, settings: dict) -> bool:
        return isinstance(member, discord.Member) and _may_manage(member, settings)

    @staticmethod
    def _collect(message: discord.Message):
        """(attachments, text) of the message and of every forwarded snapshot in it."""
        atts = list(message.attachments)
        texts = [message.content or ""]
        for e in message.embeds:
            texts += [e.title or "", e.description or ""]
        for snap in getattr(message, "message_snapshots", None) or []:
            atts += list(getattr(snap, "attachments", []) or [])
            texts.append(getattr(snap, "content", "") or "")
            for e in getattr(snap, "embeds", []) or []:
                texts += [e.title or "", e.description or ""]
        text = "\n".join(t for t in texts if t and t.strip())
        text = re.sub(r"<@!?(\d{15,25})>",
                      lambda m: (f"@{message.guild.get_member(int(m.group(1))).display_name}"
                                 if message.guild.get_member(int(m.group(1))) else m.group(0)), text)
        return atts, text

    @staticmethod
    async def _reply(message, text: str):
        try:
            await message.reply(text[:1900], mention_author=False,
                                allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass

    async def _handle_message(self, message, pair, atts, text, settings=None):
        guild = message.guild
        schems = [a for a in atts if sp.file_ext(a.filename)]
        photos = [a for a in atts if _is_image(a) and not sp.file_ext(a.filename)]
        if len(schems) > 1:
            return await self._reply(message, "⚠️ Send **one** schematic per message. Nothing was posted.")
        if len(photos) + 1 > MAX_FILES:
            return await self._reply(message, f"⚠️ Too many photos: Discord allows {MAX_FILES - 1} photos plus the schematic in one post.")
        limit = guild.filesize_limit
        if sum(a.size for a in schems + photos) > limit:
            return await self._reply(message, f"⚠️ The files are bigger than this server's upload limit ({limit // (1024 * 1024)} MB). Nothing was posted.")

        res = await asyncio.to_thread(sp.extract, text)
        if not res.get("creator") and (settings or {}).get("unknown_creator", True):
            res["creator"] = sp.UNKNOWN_CREATOR          # dashboard option: no creator found -> "Unknown"
        missing = [k for k in ("title", "creator") if not res.get(k)]
        if missing:
            return await self._reply(
                message, f"⚠️ I could not find the **{' and '.join(missing)}** in this message. Nothing was posted. "
                         "Add a line like `Title: ...` or `Original Creator: ...` and forward it again.")

        schem = schems[0]
        try:
            schem_bytes = await _download(schem)
            photo_data = [(a.filename, await _download(a)) for a in photos]
        except Exception as e:  # noqa: BLE001
            return await self._reply(message, f"❌ I could not download the files ({type(e).__name__}). Nothing was posted.")

        # the staff member who forwarded it earns the points (the value is frozen on the record now)
        award = {"user_id": str(message.author.id), "name": message.author.display_name[:64],
                 "points": spts.points_for_pair(settings or {}, pair)}
        ok, info = await self.publish(guild, pair, res["title"], res["creator"], res.get("sn"),
                                      sp.file_ext(schem.filename), schem_bytes, photo_data,
                                      source_id=f"msg:{message.id}", award=award)
        if ok and award["points"] > 0:
            info += f" (+{award['points']} points)"
        await self._reply(message, info)

    # ── shared: reserve number, rename, post ────────────────────────────────
    async def publish(self, guild, pair, title, creator, sn, ext, schem_bytes, photo_data, source_id, award=None):
        """Returns (ok, message_for_staff). Caller holds the guild lock.
        `award` = {user_id, name, points} gives the points to that member; None (dashboard "Add by hand") gives none."""
        db = self.db
        post_ch = guild.get_channel(int(pair["post_channel_id"])) if str(pair.get("post_channel_id", "")).isdigit() else None
        if post_ch is None:
            return False, "❌ The post channel for this pair is missing. Fix it on the dashboard. Nothing was posted."
        perms = post_ch.permissions_for(guild.me)
        if not (perms.view_channel and perms.send_messages and perms.attach_files):
            return False, f"❌ I need **Send Messages** and **Attach Files** in {post_ch.mention}. Nothing was posted."

        base = {"guild_id": str(guild.id), "pair_id": pair.get("id"), "title": title, "creator": creator,
                "description": None, "filename": "", "post_channel_id": str(post_ch.id), "post_message_id": "",
                "source_message_id": source_id, "status": "posting", "created_at": _utcnow(),
                "points": int(award["points"]) if award else 0,
                "awarded_to": str(award["user_id"]) if award else "",
                "awarded_name": str(award.get("name") or "") if award else ""}
        try:
            number = await asyncio.to_thread(reserve_record, db, guild.id, base, sn)
        except NumberTaken as e:
            return False, f"⚠️ Number **{e.args[0]}** is already used by another schematic. Nothing was posted."
        except DuplicateKeyError:
            return False, "ℹ️ This message was already processed."
        except Exception as e:  # noqa: BLE001
            logger.error(f"schematics reserve failed: {e}", exc_info=True)
            return False, f"❌ Database error ({type(e).__name__}). Nothing was posted."

        filename = sp.build_filename(pair.get("filename_format"), title, creator, number, ext)
        text = sp.render_post(pair, title, creator, number, emojis=_guild_emojis(guild),
                              poster_id=award["user_id"] if award else None)
        files = [discord.File(io.BytesIO(schem_bytes), filename=filename)]
        files += [discord.File(io.BytesIO(b), filename=n) for n, b in photo_data]
        try:
            msg = await post_ch.send(content=text, files=files, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            await asyncio.to_thread(lambda: db["schematics"].delete_one(
                {"guild_id": str(guild.id), "number": number, "status": "posting"}))
            return False, f"❌ Discord refused the post ({e.status}). Nothing was posted."
        await asyncio.to_thread(lambda: db["schematics"].update_one(
            {"guild_id": str(guild.id), "number": number},
            {"$set": {"post_message_id": str(msg.id), "filename": filename, "status": "posted"}}))
        return True, f"✅ Posted as **#{number}** in {post_ch.mention}: {msg.jump_url}"

    # ── edit / delete (dashboard jobs) ──────────────────────────────────────
    async def edit_record(self, guild, number: int, fields: dict):
        db = self.db
        gid = str(guild.id)
        rec = await asyncio.to_thread(lambda: db["schematics"].find_one({"guild_id": gid, "number": number}))
        if not rec or rec.get("status") != "posted":
            return False, f"Schematic #{number} was not found."
        pairs = await asyncio.to_thread(load_pairs, db, guild.id)
        pair = next((p for p in pairs if p.get("id") == rec.get("pair_id")), {})

        title = (fields.get("title") or rec["title"]).strip()
        creator = (fields.get("creator") or rec["creator"]).strip()
        desc = fields["description"] if "description" in fields else rec.get("description")
        desc = (desc or "").strip() or None
        new_no = int(fields.get("number") or number)

        ch = guild.get_channel(int(rec["post_channel_id"]))
        if ch is None:
            return False, "The post channel no longer exists."
        try:
            msg = await ch.fetch_message(int(rec.get("post_message_id") or rec.get("message_id")))
        except discord.NotFound:
            return False, "The Discord post was deleted. Delete this record and add it again."
        except discord.HTTPException as e:
            return False, f"Could not open the Discord post ({e.status})."

        old_file = next((a for a in msg.attachments if sp.file_ext(a.filename)), None)
        ext = sp.file_ext(old_file.filename) if old_file else ""
        new_name = sp.build_filename(pair.get("filename_format"), title, creator, new_no, ext)
        text = sp.render_post(pair, title, creator, new_no, description=desc, emojis=_guild_emojis(guild),
                              poster_id=rec.get("awarded_to") or None)

        if new_no != number:
            try:
                await asyncio.to_thread(lambda: db["schematics"].update_one(
                    {"guild_id": gid, "number": number}, {"$set": {"number": new_no}}))
            except DuplicateKeyError:
                return False, f"Number {new_no} is already used."
            await asyncio.to_thread(lambda: db["schematic_counters"].update_one(
                {"_id": gid}, {"$max": {"last": new_no}}, upsert=True))
        try:
            if old_file is not None and old_file.filename != new_name:
                # a post cannot rename an attachment: re-upload every file, the renamed schematic included
                files = []
                for a in msg.attachments:
                    files.append(discord.File(io.BytesIO(await _download(a)),
                                              filename=new_name if a.id == old_file.id else a.filename))
                await msg.edit(content=text, attachments=files, allowed_mentions=discord.AllowedMentions.none())
            else:
                await msg.edit(content=text, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            if new_no != number:                                    # undo the number change
                await asyncio.to_thread(lambda: db["schematics"].update_one(
                    {"guild_id": gid, "number": new_no}, {"$set": {"number": number}}))
            return False, f"Discord refused the edit ({e.status})."
        await asyncio.to_thread(lambda: db["schematics"].update_one(
            {"guild_id": gid, "number": new_no},
            {"$set": {"title": title, "creator": creator, "description": desc,
                      "filename": new_name or rec.get("filename", ""), "edited_at": _utcnow()}}))
        return True, f"Updated #{new_no}."

    async def delete_record(self, guild, number: int):
        db = self.db
        gid = str(guild.id)
        rec = await asyncio.to_thread(lambda: db["schematics"].find_one({"guild_id": gid, "number": number}))
        if not rec:
            return False, f"Schematic #{number} was not found."
        ch = guild.get_channel(int(rec["post_channel_id"])) if str(rec.get("post_channel_id", "")).isdigit() else None
        note = ""
        mid = rec.get("post_message_id") or rec.get("message_id") or ""
        if ch is not None and str(mid).isdigit():
            try:
                await ch.get_partial_message(int(mid)).delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as e:
                note = f" The Discord post could not be deleted ({e.status}); delete it by hand."
        await asyncio.to_thread(lambda: db["schematics"].delete_one({"guild_id": gid, "number": number}))
        return True, f"Deleted #{number}.{note}"

    # ── dashboard job queue ─────────────────────────────────────────────────
    @tasks.loop(seconds=5)
    async def process_jobs(self):
        db = self.db
        if db is None:
            return
        while True:
            job = await asyncio.to_thread(lambda: db["schematic_jobs"].find_one_and_update(
                {"status": "queued"}, {"$set": {"status": "working", "started_at": _utcnow()}},
                sort=[("created_at", 1)], return_document=ReturnDocument.AFTER))
            if not job:
                break
            try:
                ok, msg = await self._run_job(job)
            except Exception as e:  # noqa: BLE001
                logger.error(f"schematic job failed: {e}", exc_info=True)
                ok, msg = False, f"Unexpected error: {type(e).__name__}"
            await asyncio.to_thread(lambda: db["schematic_jobs"].update_one(
                {"_id": job["_id"]}, {"$set": {"status": "done" if ok else "error", "result": msg,
                                               "finished_at": _utcnow()}}))
        # keep the queue small: forget finished jobs after a week
        week = _utcnow() - timedelta(days=7)
        await asyncio.to_thread(lambda: db["schematic_jobs"].delete_many(
            {"status": {"$in": ["done", "error"]}, "finished_at": {"$lt": week}}))

    @process_jobs.before_loop
    async def _before_jobs(self):
        await self.bot.wait_until_ready()

    async def _run_job(self, job: dict):
        guild = self.bot.get_guild(int(job["guild_id"]))
        if guild is None:
            return False, "The bot is not in that server."
        op = job.get("op")
        async with _lock(guild.id):
            if op == "delete":
                return await self.delete_record(guild, int(job["number"]))
            if op == "edit":
                return await self.edit_record(guild, int(job["number"]), job.get("fields") or {})
            if op == "add":
                return await self._job_add(guild, job)
            if op == "reset_points":
                n = await asyncio.to_thread(spts.reset_points, self.db, guild.id)
                return True, f"Points reset on {n} schematic(s)."
        return False, f"Unknown job type {op!r}."

    async def _job_add(self, guild, job):
        db = self.db
        import gridfs
        fs = gridfs.GridFS(db, collection="schematic_files")
        ids = [job.get("schem_file_id")] + list(job.get("photo_file_ids") or [])
        try:
            pairs = await asyncio.to_thread(load_pairs, db, guild.id)
            pair = next((p for p in pairs if p.get("id") == job.get("pair_id")), None)
            if pair is None:
                return False, "That channel pair no longer exists."
            try:
                gf = await asyncio.to_thread(lambda: fs.get(job["schem_file_id"]))
                schem_bytes = await asyncio.to_thread(gf.read)
                photos = []
                for pid, name in zip(job.get("photo_file_ids") or [], job.get("photo_names") or []):
                    pf = await asyncio.to_thread(lambda pid=pid: fs.get(pid))
                    photos.append((name, await asyncio.to_thread(pf.read)))
            except Exception as e:  # noqa: BLE001
                return False, f"Uploaded files could not be read ({type(e).__name__})."
            if len(photos) + 1 > MAX_FILES:
                return False, f"Too many photos (max {MAX_FILES - 1})."
            if len(schem_bytes) + sum(len(b) for _, b in photos) > guild.filesize_limit:
                return False, f"The files are bigger than this server's upload limit ({guild.filesize_limit // (1024 * 1024)} MB)."
            ok, info = await self.publish(guild, pair, job["title"], job["creator"], job.get("number"),
                                          sp.file_ext(job.get("schem_name", "")), schem_bytes, photos,
                                          source_id=f"job:{job['_id']}")
            return ok, re.sub(r"[*]", "", info)
        finally:
            for fid in ids:
                try:
                    await asyncio.to_thread(lambda fid=fid: fs.delete(fid))
                except Exception:  # noqa: BLE001
                    pass

    # ── commands: /schematic leaderboard | edit | delete ────────────────────
    @commands.hybrid_group(name="schematic", description="Schematic posting (staff)", invoke_without_command=True)
    async def group(self, ctx: commands.Context):
        if ctx.invoked_subcommand is None:
            await ctx.send(embed=base_embed(
                description="`/schematic leaderboard` for the points board, `/schematic edit` and "
                            "`/schematic delete` by the number on the post."))

    async def _gate(self, ctx: commands.Context):
        """The schematic settings if the author may use these commands; otherwise replies and returns None."""
        if ctx.guild is None or self.db is None:
            await ctx.send(embed=error_embed("Schematics are not available right now."), ephemeral=True)
            return None
        settings = await self._settings(ctx.guild.id)
        if not isinstance(ctx.author, discord.Member) or not _may_manage(ctx.author, settings):
            await ctx.send(embed=error_embed(
                "Only the server owner or the picked schematic role can use this."),
                ephemeral=True)
            return None
        return settings

    @group.command(name="leaderboard", description="Show the schematic points leaderboard to everyone (staff)")
    @command_check()
    async def leaderboard(self, ctx: commands.Context):
        if await self._gate(ctx) is None:
            return
        rows = await asyncio.to_thread(spts.top_points, self.db, ctx.guild.id)
        embed = discord.Embed(title="🏆 Schematic Leaderboard", description=spts.render_leaderboard(rows),
                              color=0xF1C40F)
        embed.set_footer(text="Points for every schematic you post")
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @group.command(name="edit", description="Change a posted schematic's title, creator, description or number (staff)")
    @command_check()
    async def edit(self, ctx: commands.Context, number: int, title: typing.Optional[str] = None,
                   creator: typing.Optional[str] = None, description: typing.Optional[str] = None,
                   new_number: typing.Optional[int] = None):
        """description: send - to go back to the pair's description."""
        if await self._gate(ctx) is None:
            return
        fields, bad = {}, None
        if number < 1 or number > 999_999_999 or (new_number is not None and not 1 <= new_number <= 999_999_999):
            bad = "Numbers must be between 1 and 999999999."
        if title is not None and title.strip():
            fields["title"] = title.strip()
            bad = bad or ("The title is longer than 100 characters." if len(fields["title"]) > 100 else None)
        if creator is not None and creator.strip():
            fields["creator"] = creator.strip()
            bad = bad or ("The creator is longer than 64 characters." if len(fields["creator"]) > 64 else None)
        if description is not None and description.strip():
            fields["description"] = "" if description.strip() == "-" else description.strip()
            bad = bad or ("The description is longer than 1000 characters." if len(fields["description"]) > 1000 else None)
        if new_number is not None and new_number != number:
            fields["number"] = int(new_number)
        if bad or not fields:
            return await ctx.send(embed=error_embed(
                bad or "Tell me what to change: title, creator, description or new_number."), ephemeral=True)
        await ctx.defer(ephemeral=True)
        async with _lock(ctx.guild.id):
            if fields.get("number") and await asyncio.to_thread(lambda: self.db["schematics"].find_one(
                    {"guild_id": str(ctx.guild.id), "number": fields["number"]}, {"_id": 1})):
                ok, msg = False, f"Number {fields['number']} is already used."
            else:
                ok, msg = await self.edit_record(ctx.guild, int(number), fields)
        await ctx.send(embed=(base_embed(description=f"✅ {msg}") if ok else error_embed(msg)), ephemeral=True)

    @group.command(name="delete", description="Delete a posted schematic and its Discord post (staff)")
    @command_check()
    async def delete(self, ctx: commands.Context, number: int):
        if await self._gate(ctx) is None:
            return
        await ctx.defer(ephemeral=True)
        async with _lock(ctx.guild.id):
            ok, msg = await self.delete_record(ctx.guild, int(number))
        await ctx.send(embed=(base_embed(description=f"✅ {msg}") if ok else error_embed(msg)), ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Schematics(bot))
