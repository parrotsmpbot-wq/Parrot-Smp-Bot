"""
Reusable command-permission template.

Drop @command_check() on top of ANY hybrid/slash command in ANY cog and you get,
for free:
  1. Auto-registration into the dashboard "Command Permissions" page on first run
     (so you never have to manually add a command to the dashboard).
  2. Enforcement: command is BLOCKED for everyone except server Administrators
     until it is explicitly turned on + given allowed roles in the dashboard.
  3. Works identically whether the command is invoked as a slash command (/)
     or as a text command using the guild's custom prefix (?, !, etc).
  4. An optional per-command text prefix (max 5 characters), also set on the same
     Command Permissions page. Resolution order: the command's own prefix, then the
     server prefix, then "/". Slash commands always stay "/".

Usage in a cog:

    from utils.permissions import command_check

    @commands.hybrid_group(name="ticket")
    async def ticket(self, ctx):
        ...

    @ticket.command(name="close")
    @command_check()
    async def ticket_close(self, ctx, reason: str = None):
        ...

The decorator infers the dashboard-visible command name from the command's
qualified name (e.g. "ticket close") and the cog it belongs to automatically -
nothing else needs to be passed in for the common case.
"""
import contextvars
import functools
import time
from discord.ext import commands
from database import models
from utils.embeds import error_embed

from utils.log import get_logger
from utils.hierarchy import is_guild_owner
logger = get_logger(__name__)


# Set only by the dashboard /admin Console while it runs a command on purpose.
# It skips the per-server permission gate below. Never set anywhere else.
console_bypass = contextvars.ContextVar("console_bypass", default=False)

# guild_id -> (read_at, {command: prefix}). Command prefixes change on the Commands
# page, so a short cache keeps the prefix callable (called for EVERY message) cheap.
_PREFIX_CACHE = {}
_PREFIX_CACHE_SECONDS = 30


async def command_prefixes(guild_id: int) -> dict:
    """{command: prefix} for the commands that override the server prefix."""
    hit = _PREFIX_CACHE.get(guild_id)
    now = time.monotonic()
    if hit and now - hit[0] < _PREFIX_CACHE_SECONDS:
        return hit[1]
    found = {}
    try:
        rows = await models.get_all_command_permissions(guild_id)
    except Exception as e:
        logger.error(f"[permissions] couldn't read command prefixes: {e}")
        return hit[1] if hit else {}
    for row in rows:
        prefix = (row.get("prefix") or "").strip()
        if prefix:
            found[row["command"]] = prefix[:5]
    _PREFIX_CACHE[guild_id] = (now, found)
    return found


def forget_prefix_cache(guild_id: int = None) -> None:
    """Drop the cache after the dashboard saves a prefix (its own process, so this
    only helps in the same process - the bot re-reads within 30 seconds anyway)."""
    if guild_id is None:
        _PREFIX_CACHE.clear()
    else:
        _PREFIX_CACHE.pop(guild_id, None)


async def get_prefix_for_command(guild_id: int, command_name: str, bot=None) -> str:
    """The prefix a text command is actually invoked with: its own override, else the
    server prefix, else '/'. A slash command is always '/', handled by Discord."""
    overrides = await command_prefixes(guild_id)
    if command_name in overrides:
        return overrides[command_name]
    return await models.get_prefix(guild_id)


def _used_prefix(ctx) -> str:
    """The prefix the member actually typed ('' for a slash command)."""
    if getattr(ctx, "interaction", None) is not None:
        return "/"
    return (ctx.prefix or "/").strip()


async def _prefix_allowed(ctx, command_name: str) -> bool:
    """A command with its own prefix may only be run with that prefix. Servers that
    never set one keep working exactly as before (server prefix or '/')."""
    if getattr(ctx, "interaction", None) is not None:
        return True
    overrides = await command_prefixes(ctx.guild.id)
    own = overrides.get(command_name)
    if not own:
        return True
    return _used_prefix(ctx) == own


def command_check():
    def decorator(func):
        @functools.wraps(func)
        async def wrapper(self, ctx, *args, **kwargs):
            guild_id = ctx.guild.id if ctx.guild else None
            command_name = ctx.command.qualified_name

            if guild_id is None:
                await ctx.send(embed=error_embed("This command can only be used in a server."))
                return

            if console_bypass.get():
                return await func(self, ctx, *args, **kwargs)

            # Make sure it's registered so it shows up on the dashboard
            await models.register_command(guild_id, command_name, self.__class__.__name__)

            perm = await models.get_command_permission(guild_id, command_name)

            is_admin = is_guild_owner(ctx.author)   # only the server owner bypasses; Administrator does not

            if perm.get("admin_only", True) or not perm.get("enabled", False):
                # Not yet configured on the dashboard - server owner only
                if not is_admin:
                    await ctx.send(embed=error_embed(
                        "This command hasn't been enabled yet. Ask an admin to "
                        "turn it on in the dashboard's **Command Permissions** page."
                    ))
                    return
            else:
                allowed_roles = set(perm.get("allowed_roles", []))
                user_role_ids = {str(r.id) for r in ctx.author.roles}
                if not is_admin and not (allowed_roles & user_role_ids):
                    await ctx.send(embed=error_embed("You don't have permission to use this command."))
                    return

            if not await _prefix_allowed(ctx, command_name):
                own = (await command_prefixes(guild_id)).get(command_name)
                await ctx.send(embed=error_embed(
                    f"Use **`{own}{command_name}`** for this command - an admin set its own prefix "
                    f"on the dashboard's **Command Permissions** page."
                ))
                return

            return await func(self, ctx, *args, **kwargs)
        wrapper.__command_check__ = True
        return wrapper
    return decorator


async def get_prefix_for_guild(bot, message):
    """Used by main.py as the bot's command_prefix callable - pulls the per-guild
    custom prefix from the dashboard/mongo, falls back to '/', and includes any
    per-command prefixes so a message like `!bm panel` is parsed too."""
    if message.guild is None:
        return commands.when_mentioned_or("/")(bot, message)
    prefixes = [await models.get_prefix(message.guild.id)]
    try:
        overrides = await command_prefixes(message.guild.id)
    except Exception:
        overrides = {}
    content = message.content or ""
    for prefix in set(overrides.values()):
        if content.startswith(prefix):
            prefixes.append(prefix)
    return commands.when_mentioned_or(*prefixes)(bot, message)


async def register_all_commands(bot, guild_ids=None):
    """Register every @command_check() command for the given guilds (default: all
    guilds the bot is in), so they all show on the dashboard's Command Permissions
    page without anyone having to run them first. Safe to call repeatedly -
    models.register_command never overwrites an existing entry."""
    targets = []
    for cmd in bot.walk_commands():
        if getattr(cmd.callback, "__command_check__", False):
            cog_name = cmd.cog.__class__.__name__ if cmd.cog else "Unknown"
            targets.append((cmd.qualified_name, cog_name))

    # Slash-only commands (no text form) that are flagged the same way, e.g. the Build Service.
    try:
        for cmd in bot.tree.walk_commands():
            if getattr(getattr(cmd, "callback", None), "__command_check__", False):
                targets.append((cmd.qualified_name, "Builds"))
    except Exception as e:  # noqa: BLE001
        logger.error(f"[permissions] couldn't walk slash commands: {e}")
    seen = set()
    targets = [t for t in targets if not (t[0] in seen or seen.add(t[0]))]

    if guild_ids is None:
        guild_ids = [g.id for g in bot.guilds]

    for gid in guild_ids:
        for name, cog_name in targets:
            await models.register_command(gid, name, cog_name)
    try:
        await models.purge_removed_commands()
    except Exception as e:
        logger.error(f"[permissions] couldn't clean up removed commands: {e}")
    logger.info(f"[permissions] registered {len(targets)} command(s) for {len(guild_ids)} guild(s)")
