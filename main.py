"""Bot entrypoint - creates client, loads cogs, connects DB, starts bot AND the dashboard.

Runs as a single process (one Railway service): the dashboard's Flask app runs in a
background thread, the Discord bot runs on the main asyncio event loop. This avoids
needing Railway's Procfile worker/web split, which requires two separate services to
actually both start - a single Railway service only runs one process type.
"""
import asyncio
import os
import threading

import discord
from discord.ext import commands

import branding
from config import settings
from utils.permissions import get_prefix_for_guild, register_all_commands

from utils.log import get_logger
logger = get_logger(__name__)

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.voice_states = True  # for voice join/leave logs
intents.presences = True     # status roles read custom statuses (Privileged Intent: enable it in the Developer Portal)

class PrivateTree(discord.app_commands.CommandTree):
    """Private bot (GUILD_ID set): slash commands only work in that one server."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if branding.guild_allowed(interaction.guild_id):
            return True
        try:
            await interaction.response.send_message("This bot is private.", ephemeral=True)
        except Exception:
            pass
        return False


bot = commands.Bot(command_prefix=get_prefix_for_guild, intents=intents, help_command=None,
                   tree_cls=PrivateTree)


@bot.check
async def _private_only(ctx):
    """Same lock for text commands."""
    return branding.guild_allowed(ctx.guild.id if ctx.guild else None)


async def _leave_unallowed_guilds():
    if not branding.private():
        return
    for g in list(bot.guilds):
        if not branding.guild_allowed(g.id):
            logger.warning(f"Private bot: leaving {g.name} ({g.id}).")
            try:
                await g.leave()
            except Exception as e:
                logger.error(f"Couldn't leave {g.id}: {e}")
    if bot.get_guild(branding.guild_id()) is None:
        logger.warning(f"Private bot: I'm not in the GUILD_ID server ({branding.guild_id()}) yet.")

# The bot's async (motor) database, used by the cogs that own their own settings
# (status roles, partner counter, trigger embeds, build service).
from database.mongo import get_db  # noqa: E402
bot.db = get_db()

COGS = [
    "cogs.events",
    "cogs.tickets",
    "cogs.ticket_automations",
    "cogs.transcript_cleanup",
    "cogs.help",
    "cogs.giveaways",
    "cogs.logs",
    "cogs.vouches",
    "cogs.applications",
    "cogs.moderation",
    "cogs.automod",
    "cogs.invite_tracker",
    "cogs.anti_nuke",
    "cogs.utilities",
    "cogs.changes",
    "cogs.staff_strikes",
    "cogs.welcome",
    "cogs.join_ads",
    "cogs.taskbook",
    "cogs.ticket_ratings",
    "cogs.bot_profile",
    "cogs.staff_activity",
    "cogs.loa",
    "cogs.leveling",
    "cogs.admin_tools",
    "cogs.spawner_panel",
    "cogs.member_tools",
    "cogs.staff_tools",
    "cogs.role_panels",
    "cogs.announcements",
    "cogs.staff_automation",
    "cogs.status_roles",
    "cogs.partners",
    "cogs.trigger_embeds",
    "cogs.render",
    "cogs.builds",
    "cogs.schematics",
    "cogs.ai_chat",
    "cogs.market",
]


@bot.event
async def on_ready():
    logger.info(f"Logged in as {bot.user} ({bot.user.id})")
    await _leave_unallowed_guilds()
    try:
        synced = await bot.tree.sync()
        logger.info(f"Synced {len(synced)} slash command(s).")
    except Exception as e:
        logger.error(f"Slash sync failed: {e}")

    try:
        await register_all_commands(bot)
    except Exception as e:
        logger.error(f"Command registration failed: {e}")


@bot.event
async def on_guild_join(guild):
    if not branding.guild_allowed(guild.id):
        logger.warning(f"Private bot: refusing to join {guild.name} ({guild.id}), leaving.")
        try:
            await guild.leave()
        except Exception as e:
            logger.error(f"Couldn't leave {guild.id}: {e}")
        return
    try:
        await register_all_commands(bot, [guild.id])
    except Exception as e:
        logger.error(f"Command registration failed for {guild.id}: {e}")


def run_dashboard():
    """Runs the Flask dashboard in this background thread. Bot-Hosting injects
    SERVER_PORT and Railway injects PORT - the dashboard must bind to whichever the
    host gives us, not DASHBOARD_PORT. Order: SERVER_PORT, PORT, DASHBOARD_PORT."""
    from dashboard.app import app
    port = int(os.getenv("SERVER_PORT") or os.getenv("PORT") or settings.DASHBOARD_PORT)
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


async def main():
    threading.Thread(target=run_dashboard, daemon=True).start()

    async with bot:
        for cog in COGS:
            try:
                await bot.load_extension(cog)
                logger.info(f"Loaded {cog}")
            except Exception as e:
                logger.error(f"Failed to load {cog}: {e}")
        await bot.start(settings.DISCORD_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())