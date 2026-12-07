"""Makes the bot's Discord profile match the branding: username from BOT_NAME and avatar
from dashboard/static/logo.png.

It only runs when BOT_NAME is set (an empty BOT_NAME leaves your Discord profile alone), and
only changes what is different: what was applied last time is remembered in the database, so a
normal restart changes nothing. Discord limits how often a bot may rename itself, so a refusal
is logged and tried again on the next start.
"""
import hashlib
import os

import discord

import branding
from database.mongo import bot_settings_col
from utils.log import get_logger

logger = get_logger(__name__)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


async def sync_profile(bot) -> None:
    if not branding.NAME or bot.user is None:
        return
    try:
        state = await bot_settings_col().find_one({"_id": "brand_sync"}) or {}
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Brand sync skipped (database): {e}")
        return
    done = {}

    name = branding.name()
    if bot.user.name != name and state.get("name") != name:
        try:
            await bot.user.edit(username=name)
            done["name"] = name
            logger.info(f"Bot renamed to {name}.")
        except discord.HTTPException as e:
            logger.warning(f"Couldn't set the bot's Discord name to {name!r}: {e}")

    logo = os.path.join(_ROOT, "dashboard", "static", branding.LOGO_FILE)
    try:
        with open(logo, "rb") as f:
            data = f.read()
    except OSError:
        data = b""
    digest = hashlib.sha256(data).hexdigest() if data else ""
    if data and state.get("logo") != digest:
        try:
            await bot.user.edit(avatar=data)
            done["logo"] = digest
            logger.info("Bot avatar updated from the logo.")
        except discord.HTTPException as e:
            logger.warning(f"Couldn't set the bot's avatar: {e}")

    if done:
        try:
            await bot_settings_col().update_one({"_id": "brand_sync"}, {"$set": done}, upsert=True)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Couldn't save brand sync state: {e}")
