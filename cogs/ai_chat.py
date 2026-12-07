"""
Server assistant AI: @mention the bot (or reply to it) and it helps with this server.

Pixel Bot's AI is OFF by default per server. It's switched on (and web search
enabled) on the dashboard's new **AI Chat** tab (sidebar -> AI Chat), or
equivalently from /admin -> AI Keys (where the LLM API keys also live).

When enabled, the AI:
  - chats when @mentioned or when someone replies to one of its messages,
  - can read live data about this server (utils/ai_data.py),
  - can run ANY loaded bot command on behalf of the person talking to it.
    It does this through the SAME `console_bypass` ContextVar the /admin
    Console uses, so the per-server enable/role gate in @command_check is
    bypassed. Discord-level permission checks (administrator, manage_guild,
    role hierarchy) are NOT bypassed: the AI obeys the same Discord perms
    the user has.
  - can search the web when web search is enabled AND a Tavily key is set,
  - remembers short facts per (guild, user).

There are NO slash commands for the AI itself. It is mentioned-only.

Per-server settings live in guild_settings.ai_chat {enabled, search_enabled}.
"""
import asyncio
import json
import re
from datetime import datetime, timezone

import discord
from discord.ext import commands

from database import models
from utils import llm, memory
from utils.embeds import base_embed, error_embed
from utils.log import get_logger

logger = get_logger(__name__)

# personality + ai_actions + ai_tools depend on utils.console_runner / utils.personality.
# If those files are missing (partial deployment), the cog still loads but with
# degraded behaviour: no personality prompt and no command-running. Re-upload
# the latest PixelBot.zip to fix.
try:
    from utils.personality import PERSONALITY, OWNER_USER_ID, OWNER_NAME
except ImportError as _e:
    logger.warning("cogs.ai_chat: utils.personality unavailable (%s). Using a "
                   "default system prompt.", _e)
    PERSONALITY = ("You are a Discord server assistant. You help with this "
                   "server's tickets, builds, market and any command the bot has.")
    OWNER_USER_ID = ""
    OWNER_NAME = "the bot owner"

try:
    from utils import ai_actions, ai_tools
    _AI_ACTIONS_AVAILABLE = True
except ImportError as _e:
    logger.warning("cogs.ai_chat: ai_actions / ai_tools unavailable (%s) — "
                   "the AI can chat but can't run commands. Re-upload the "
                   "latest PixelBot.zip to fix this.", _e)
    ai_actions = None
    ai_tools = None
    _AI_ACTIONS_AVAILABLE = False

COOLDOWN_SECONDS = 4
CHUNK = 1900
MAX_INPUT = 1800

# Tiny canned replies for things that don't need a model call
_TINY = {
    "thanks": "you're welcome!",
    "thank you": "you're welcome!",
    "ty": "anytime!",
}


class AiChat(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._cd = commands.CooldownMapping.from_cooldown(
            1, COOLDOWN_SECONDS, commands.BucketType.member
        )

    # ------------------------------------------------------------------
    # Activation / settings
    # ------------------------------------------------------------------
    async def _cfg(self, guild_id: int) -> dict:
        s = await models.get_guild_settings(guild_id)
        ai = s.get("ai_chat") or {}
        return {
            "enabled": bool(ai.get("enabled", False)),
            "search_enabled": bool(ai.get("search_enabled", False)),
        }

    async def _is_owner_bypass(self, user_id: int) -> bool:
        """The owner can always use the AI, even in a server where it's off,
        when the /admin 'Owner bypass' tick is on."""
        try:
            from dashboard import db as dashboard_db
            doc = dashboard_db.get_db().bot_settings.find_one({"_id": "ai_owner_bypass"}) or {}
        except Exception:
            doc = {}
        if not doc.get("enabled", False):
            return False
        owner_id = (OWNER_USER_ID or "").strip()
        return bool(owner_id) and str(user_id) == owner_id

    # ------------------------------------------------------------------
    # Trigger: mention or reply
    # ------------------------------------------------------------------
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not message.guild or message.author.bot:
            return
        bot_user = self.bot.user
        if bot_user is None:
            return

        mentioned = bot_user in message.mentions
        replied_to_us = False
        if message.reference and message.reference.message_id:
            try:
                ref = message.reference.resolved or await message.channel.fetch_message(message.reference.message_id)
                replied_to_us = bool(ref and ref.author and ref.author.id == bot_user.id)
            except Exception:
                replied_to_us = False
        if not mentioned and not replied_to_us:
            return

        cfg = await self._cfg(message.guild.id)
        if not cfg["enabled"] and not await self._is_owner_bypass(message.author.id):
            return
        if not llm.is_configured():
            return  # silent: no key set yet

        # Cooldown
        bucket = self._cd.get_bucket(message)
        retry = bucket.update_rate_limit()
        if retry:
            return

        # Strip the mention / reply prefix from the content
        text = message.content
        text = re.sub(rf"<@!?{bot_user.id}>", "", text).strip()
        if not text:
            return
        if len(text) > MAX_INPUT:
            text = text[:MAX_INPUT] + "…"

        asyncio.create_task(self._handle(message, text, cfg))

    # ------------------------------------------------------------------
    # Main flow
    # ------------------------------------------------------------------
    async def _handle(self, message: discord.Message, text: str, cfg: dict):
        async with message.channel.typing():
            try:
                reply = await self._generate(message, text, cfg)
            except Exception as e:  # noqa: BLE001
                logger.warning("ai_chat failed: %s", e)
                reply = f"I couldn't answer that right now ({type(e).__name__})."
        reply = (reply or "").strip() or "…"
        # Split long replies
        for i in range(0, len(reply), CHUNK):
            await message.channel.send(reply[i:i + CHUNK], allowed_mentions=discord.AllowedMentions.none())

    async def _generate(self, message: discord.Message, text: str, cfg: dict) -> str:
        bot_user = self.bot.user
        # System prompt with personality + per-user memory
        mem_block = await memory.memory_block(message.guild.id, message.author.id)
        sys_parts = [PERSONALITY.strip()]
        sys_parts.append(f"\nServer: {message.guild.name} (id {message.guild.id}).")
        sys_parts.append(f"Channel: #{message.channel.name} (id {message.channel.id}).")
        sys_parts.append(f"You are talking to {message.author.display_name} (id {message.author.id}).")
        if mem_block:
            sys_parts.append("\n" + mem_block)
        system = "\n".join(sys_parts)

        user_msg = {"role": "user", "content": text}
        messages = [
            {"role": "system", "content": system},
            user_msg,
        ]

        # Tiny-reply shortcut
        low = text.lower().strip().rstrip("!.?")
        if low in _TINY:
            return _TINY[low]

        # Save the user turn
        await memory.push_turn(message.guild.id, message.author.id, "user", text)

        main_loop = asyncio.get_running_loop()
        if _AI_ACTIONS_AVAILABLE:
            try:
                names = [c["name"] for c in await ai_actions.list_commands(self.bot)]
            except Exception:  # noqa: BLE001
                names = []
            messages[0]["content"] += (
                "\n\nCOMMANDS THIS BOT HAS (slash names): " + ", ".join(names) + ".\n"
                "RULES: When the person asks you to DO something (mute, ban, warn, close a ticket, "
                "give a role...), pick the matching command from that list and call run_command - do "
                "not just explain. NEVER say a command doesn't exist without calling list_commands "
                "with a query first. 'mute' = /mute (member, duration like 10m, reason). Mentions in "
                "the message look like <@123456789>: use the digits as the member/role/channel option. "
                "If a required option is missing (who? how long?), ask ONE short question. After "
                "running, tell them the result. If run_command says no permission, say that."
            )
            tools = ai_tools.build_tools(search_enabled=cfg["search_enabled"])
            execute = ai_tools.make_executor(
                self.bot,
                guild_id=message.guild.id, channel_id=message.channel.id, member_id=message.author.id,
                search_enabled=cfg["search_enabled"],
            )
        else:
            tools = []
            execute = None
            # Tell the model it can't run commands so it doesn't try.
            messages[0]["content"] += (
                "\n\nNote: command-running is disabled on this deployment "
                "(utils/console_runner.py is missing). Tell the user to "
                "re-upload the bot's files if they ask you to run a command."
            )

        try:
            if tools:
                reply = await asyncio.get_event_loop().run_in_executor(
                    None,
                    lambda: llm.run_tool_loop(messages, tools, _sync_wrap(execute, main_loop), max_iterations=8),
                )
            else:
                reply = await asyncio.get_event_loop().run_in_executor(
                    None,
                    lambda: llm.simple_chat(messages),
                )
        except RuntimeError as e:
            return f"I couldn't reach the model right now: {str(e)[:200]}"

        # Save the assistant turn
        await memory.push_turn(message.guild.id, message.author.id, "assistant", reply)
        return reply


def _sync_wrap(async_executor, loop):
    """run_tool_loop is sync (it uses `requests`) and runs in a worker thread. Run each
    tool back on the BOT's own event loop: the database client and Discord's HTTP
    session belong to that loop and fail ("attached to a different loop") on any other.
    The loop is free, because the model call is in a thread, not on the loop."""
    def run(name, args):
        fut = asyncio.run_coroutine_threadsafe(async_executor(name, args), loop)
        try:
            return fut.result(timeout=100)
        except Exception as e:  # noqa: BLE001
            fut.cancel()
            return {"error": f"{type(e).__name__}: {str(e)[:200] or 'tool timed out'}"}

    return run


async def setup(bot: commands.Bot):
    await bot.add_cog(AiChat(bot))
