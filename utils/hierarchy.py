"""Who may act on whom.

Two rules for the whole bot:
  * Discord's Administrator permission is NOT a bypass for any bot check. The only automatic
    exception is the server owner. Everyone else needs a role set on the dashboard's
    Command Permissions page (or the feature's own role setting).
  * Nobody can act on a member, or hand out / take away a role, that is at or above their own
    top role. The server owner is the only exception. (The bot's own role is checked separately.)
"""
import discord

# A role holding any of these must never be handed out by a button/panel.
DANGEROUS_PERMS = (
    "administrator", "manage_guild", "manage_roles", "manage_channels",
    "manage_webhooks", "manage_messages", "ban_members", "kick_members",
    "moderate_members", "mention_everyone",
)

ABOVE_YOU_MEMBER = "Their top role is at or above yours, so you can't do that to them."
ABOVE_YOU_ROLE = "That role is at or above your top role, so you can't give or remove it."


def is_guild_owner(member) -> bool:
    guild = getattr(member, "guild", None)
    return bool(guild is not None and getattr(member, "id", None) == guild.owner_id)


def has_explicit_perm(member, perm: str) -> bool:
    """A permission a role actually grants. Discord's Administrator makes every permission
    read as True, so this looks at the roles themselves instead. Owner always passes."""
    if is_guild_owner(member):
        return True
    return any(getattr(r.permissions, perm, False) for r in getattr(member, "roles", []))


def outranks_member(invoker, target, *, allow_self: bool = False) -> bool:
    """May `invoker` act on `target`? Owner: always (except on themselves unless allow_self).
    Nobody can act on the owner. Otherwise the invoker's top role must be strictly above."""
    if getattr(invoker, "id", None) == getattr(target, "id", 0):
        return allow_self
    if is_guild_owner(target):
        return False
    if is_guild_owner(invoker):
        return True
    return invoker.top_role > target.top_role


def outranks_role(invoker, role: discord.Role) -> bool:
    """May `invoker` give or take away `role`? Owner always; otherwise the role must be
    strictly below the invoker's top role."""
    if is_guild_owner(invoker):
        return True
    return role < invoker.top_role


def role_is_dangerous(role: discord.Role) -> list:
    return [p for p in DANGEROUS_PERMS if getattr(role.permissions, p, False)]
