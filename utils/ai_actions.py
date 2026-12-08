"""
Run any loaded bot command on behalf of a Discord member, for the AI chat cog.

This is a thin wrapper around utils/console_runner.run_command — the SAME
code path the /admin → Console tab uses. The AI builds a fake
discord.Interaction whose replies go into a sink list, sets
`console_bypass = True` so @command_check skips its per-server gate, and
calls `bot.tree._call(interaction)`. The command tree runs the command
exactly as Discord would.

The AI runs commands AS THE PERSON talking to it (their roles + Discord
permissions are visible inside the command body, so any manual
hierarchy and permission checks inside a cog still
apply). Pixel uses only @command_check() for gating (no
@commands.has_permissions decorators anywhere), so console_bypass=True is
enough to reach EVERY command the bot has.

list_commands returns every slash / hybrid command in the tree, including
subcommands (qualified names like 'ticket close'). It does NOT skip the help
commands.
"""
import asyncio
import contextvars
from typing import Optional

import discord
from discord.ext import commands

from database import models
from utils.console_runner import list_app_commands, run_command as _run
from utils.log import get_logger
from utils.hierarchy import is_guild_owner

logger = get_logger(__name__)

MAX_REPLY = 1500           # truncated before going back to the LLM
MAX_INVOCATION = 1000      # the LLM can pass a long option string


def _can_use(perm: dict, member: discord.Member) -> bool:
    """Same rule @command_check applies to a real person (non-admins only)."""
    if perm.get("admin_only", True) or not perm.get("enabled", False):
        return False
    allowed = set(perm.get("allowed_roles", []))
    return bool(allowed & {str(r.id) for r in member.roles})


async def _is_privileged(bot, member: discord.Member) -> bool:
    if is_guild_owner(member):          # Administrator is not a bypass
        return True
    try:
        return bool(await bot.is_owner(member))
    except Exception:
        return False


async def _member(bot, guild_id: int, member_id: int):
    guild = bot.get_guild(guild_id)
    if guild is None:
        return None, None
    member = guild.get_member(member_id)
    if member is None:
        try:
            member = await guild.fetch_member(member_id)
        except Exception:
            member = None
    return guild, member


async def list_commands(bot, *, guild_id: int = 0, member_id: int = 0) -> list:
    """EVERY command, each with `allowed` = whether this person may run it
    (admins/owner: all). Showing the ones they can't run lets the AI say
    "you don't have permission" instead of "that command doesn't exist"."""
    cmds = list_app_commands(bot)
    if not guild_id or not member_id:
        return cmds
    guild, member = await _member(bot, guild_id, member_id)
    if guild is None or member is None:
        return cmds
    if await _is_privileged(bot, member):
        allowed = lambda name: True  # noqa: E731
    else:
        perms = {d.get("command"): d for d in await models.get_all_command_permissions(guild_id)}
        allowed = lambda name: _can_use(perms.get(name, {}), member)  # noqa: E731
    for c in cmds:
        c["allowed"] = allowed(c["name"])
    return cmds


async def run_command(bot, *, guild_id: int, channel_id: int, member_id: int,
                      command: str, options: Optional[dict] = None) -> dict:
    """Run a command as the given member in the given channel.

    Returns {"ok": bool, "reply": str}. The reply is the command's textual
    output (embeds flattened), capped at MAX_REPLY chars. Errors are returned
    as ok=False with a message, never raised.
    """
    command = (command or "").strip()
    if not command:
        return {"ok": False, "reply": "No command given."}

    guild = bot.get_guild(guild_id)
    if guild is None:
        return {"ok": False, "reply": "I can't see that server."}
    member = guild.get_member(member_id)
    if member is None:
        # try fetch as a fallback (rare; only if the member is offline / not cached)
        try:
            member = await guild.fetch_member(member_id)
        except Exception:
            return {"ok": False, "reply": "I couldn't find that member."}

    # Same permission rule as typing the command yourself: Command Permissions page
    # for everyone except server admins and the bot owner.
    if not await _is_privileged(bot, member):
        perm = await models.get_command_permission(guild_id, command)
        if not _can_use(perm, member):
            return {"ok": False, "reply": f"You don't have permission to use /{command}. "
                                          "An admin can allow it on the dashboard's Command Permissions page."}

    # The AI passes options as a flat dict of strings (e.g. {"reason": "spam"}).
    # console_runner already coerces them to the right types per param.
    result = await _run(
        bot,
        guild_id=guild_id,
        channel_id=channel_id,
        command=command,
        options=options or {},
        member=member,
    )
    reply = (result.get("reply") or "").strip()
    if len(reply) > MAX_REPLY:
        reply = reply[:MAX_REPLY] + "…"
    return {"ok": bool(result.get("ok")), "reply": reply or "Done (the command sent no text back)."}
