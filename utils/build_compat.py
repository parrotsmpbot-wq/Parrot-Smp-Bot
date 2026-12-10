"""Glue between the Build Service cog (cogs/builds.py) and the rest of this bot.

The Build Service was written against helper names that live elsewhere here:
  * the Minecraft worker + payment-watching helpers  -> utils/mc_worker.py, utils/pay_watch.py
  * the per-server command switch                    -> Command Permissions (database.models)
  * a synchronous database                           -> utils/sync_db.py
This module gives the cog those names, backed by what this bot already has, so the cog can stay
as written.
"""
import asyncio
import sys
from datetime import datetime, timezone

import aiohttp
import discord

from database import models
from utils import mc_worker, pay_watch
from utils.embeds import error_embed
from utils.hierarchy import is_guild_owner
from utils.log import get_logger
from utils.permissions import console_bypass

logger = get_logger(__name__)

# ── payment-watching helpers (same names / meaning as before) ──────────────────────────
WATCH_SECONDS = pay_watch.WATCH_SECONDS
POLL_GAP_SECONDS = pay_watch.POLL_GAP_SECONDS
amount_matches = pay_watch.amount_matches
fmt_ign_ok = pay_watch.fmt_ign_ok
paced = pay_watch.paced

ERRORS = {
    "not_configured": "the worker account isn't configured.",
    "no_session": "the worker account isn't linked.",
    "not_ready": "the worker account is offline right now.",
    "busy": "the account is already following someone else for another payment.",
    "not_found": "no player with that name was found.",
    "bad_user": "that doesn't look like a valid Minecraft username.",
    "error": "the bot couldn't send `/follow`.",
}
ERROR_MESSAGES = {
    "not_found": "This user doesn't exist.",
    "not_configured": "The worker account isn't set up yet.",
    "no_session": "The worker account isn't linked right now.",
    "not_ready": "The worker account is offline or reconnecting. Try again in a few seconds.",
    "busy": "The worker is busy right now. Try again in a few seconds.",
    "bad_user": "That doesn't look like a valid Minecraft username.",
    "timeout": "The lookup timed out. Try again.",
    "unauthorized": "The worker API key was rejected. Check MC_WORKER_API_KEY on the bot.",
    "forbidden": "The worker API key isn't allowed to use that account.",
    "rate_limited": "The worker API is rate-limited right now. Try again in a minute.",
}


async def _sessions(db):
    """Worker session ids that are ready to follow a player."""
    return await mc_worker.sessions(db)


async def _get(session, path, **params):
    async with session.get(mc_worker.url(path), params=params or None,
                           headers=mc_worker.headers()) as resp:
        return await resp.json(content_type=None)


# ── verified-IGN cache (collection verified_igns, synchronous db) ──────────────────────
def ign_cache_add(db, ign: str):
    """Remember an IGN that was just confirmed to exist. Never overwrites an existing entry."""
    if db is None:
        return
    try:
        db["verified_igns"].update_one(
            {"ign_lower": ign.lower()},
            {"$setOnInsert": {"ign": ign, "source": "bot", "added_at": datetime.now(timezone.utc),
                              "added_by": "bot", "uses": 0}},
            upsert=True)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"verified ign cache write failed: {e}")


def _ign_cache_get(db, ign: str) -> bool:
    try:
        r = db["verified_igns"].update_one(
            {"ign_lower": ign.lower()},
            {"$set": {"last_used_at": datetime.now(timezone.utc)}, "$inc": {"uses": 1}})
        return bool(r.matched_count)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"verified ign cache read failed: {e}")
        return False


async def check_ign(db, ign: str):
    """None if the IGN exists, else an error code ("not_found", ...). Names already in the
    verified list skip the in-game lookup; new ones are looked up once and remembered."""
    if db is not None and await asyncio.to_thread(_ign_cache_get, db, ign):
        return None
    sids = await mc_worker.sessions(db)
    if not sids:
        return "no_session"
    sid, data = await paced(pay_watch.start_follow, sids, ign, 15)
    if sid:
        await pay_watch.release_follow(sid, ign, who="ign-check")
        await asyncio.to_thread(ign_cache_add, db, ign)
        return None
    return data or "error"


def receiver_in_use(bot, receiver: str, ignore_watch_key=None) -> bool:
    """True if ANOTHER payment watch still needs the worker to follow this receiver (build pays,
    builder payouts, owner settle and extra/refund payments all live in builds.WATCHES)."""
    r = (receiver or "").strip().lower()
    builds = sys.modules.get("cogs.builds")
    if builds is not None:
        for k, w in list(getattr(builds, "WATCHES", {}).items()):
            if k != ignore_watch_key and str(w.get("receiver", "")).lower() == r:
                return True
    return pay_watch.receiver_in_use(receiver)


async def release_follow(bot, sid, receiver: str, ignore_watch_key=None, who: str = "pay") -> bool:
    """Tell the worker to stop following `receiver`, unless another payment still needs it.
    Called the moment a payment is confirmed / cancelled / times out, so the worker is free."""
    if receiver_in_use(bot, receiver, ignore_watch_key) or not sid:
        return False
    for attempt in range(3):
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
                await mc_worker.fetch_json(http, f"/follow-stop/{sid}", receiver=receiver)
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"{who}: follow-stop failed (try {attempt + 1}/3): {e}")
            await asyncio.sleep(1)
    return False


# ── permissions ────────────────────────────────────────────────────────────────────────
def ai_owner_bypass_active(member) -> bool:
    """There is no hidden super-user path any more: the AI runs commands with the asking
    person's own permissions. Kept so the cog's checks read the same."""
    return False


async def _say(interaction: discord.Interaction, text: str):
    embed = error_embed(text)
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def check_enabled_or_reply(interaction: discord.Interaction, command_name: str) -> bool:
    """The same rule every other command follows (Command Permissions page): the command must be
    switched on for one of the person's roles. The server owner always can; Discord's
    Administrator does not count. Replies and returns False when not allowed."""
    guild = interaction.guild
    if guild is None:
        await _say(interaction, "This command can only be used in a server.")
        return False
    if console_bypass.get():
        return True          # the AI path already checked permission (and any confirmation)
    try:
        await models.register_command(guild.id, command_name, "Builds")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"builds: couldn't register /{command_name}: {e}")
    perm = await models.get_command_permission(guild.id, command_name)
    owner = is_guild_owner(interaction.user)
    if perm.get("admin_only", True) or not perm.get("enabled", False):
        if not owner:
            await _say(interaction, "This command hasn't been enabled yet. Ask an admin to turn it on "
                                    "in the dashboard's **Command Permissions** page.")
            return False
        return True
    allowed = set(perm.get("allowed_roles", []))
    mine = {str(r.id) for r in getattr(interaction.user, "roles", [])}
    if not owner and not (allowed & mine):
        await _say(interaction, "You don't have permission to use this command.")
        return False
    return True


def mark_gated(*groups):
    """Flag every command in these groups so the Command Permissions page lists them
    (utils.permissions.register_all_commands looks for this flag)."""
    for g in groups:
        for cmd in g.walk_commands():
            try:
                cmd.callback.__command_check__ = True
            except (AttributeError, TypeError):
                pass
