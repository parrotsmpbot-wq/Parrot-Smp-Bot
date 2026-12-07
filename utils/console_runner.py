"""Shared "run any bot command programmatically" runner.

This is the same machinery the /admin → Console tab uses (cogs/admin_tools.py
originally owned it). It is extracted here so the AI chat cog can use the
EXACT same path: build a fake discord.Interaction whose replies go into a
sink list, set `console_bypass = True` so @command_check skips its per-server
gate, and call `bot.tree._call(interaction)`. The command tree runs the
command exactly as Discord would.

`run_command(bot, ..., member=<the user>)` runs the command as that user
(their real Discord permissions are visible inside the command body, so any
manual `if not member.guild_permissions.administrator` checks inside a cog
still apply). `run_command(bot, ..., run_as_bot=True)` runs as the bot itself
full permissions, the way the dashboard Console does.

Every slash / hybrid command the bot owns is reachable this way. Pixel uses
only @command_check() for gating (no @commands.has_permissions decorators
anywhere), so console_bypass=True is enough to reach every command.
"""
import asyncio
import time
from typing import Optional

import discord
from discord import app_commands

from utils.permissions import console_bypass
from utils.log import get_logger

logger = get_logger(__name__)

TIMEOUT = 120           # seconds a single command may take
OUTPUT_MAX = 3500       # characters kept of a reply


# ---------------------------------------------------------------------------
# Sink: captures what the command sends via interaction.response / followup
# ---------------------------------------------------------------------------
class _StubMessage:
    """What followup.send / original_response hand back, so commands that keep the
    returned message (to edit or delete it later) don't crash."""
    id = 0

    def __init__(self, sink: list, index=None):
        self._sink = sink
        self._index = index

    async def edit(self, content=None, *, embed=None, embeds=None, **kwargs):
        _record_reply(self._sink, content, embed, embeds)
        return self

    async def delete(self, *args, **kwargs):
        return None

    async def add_reaction(self, *args, **kwargs):
        return None


MODAL_NOTE = ("This command opens a pop-up form, which can't be filled from chat. "
              "The person needs to run it themselves as a slash command.")


class _StubCallback:
    """What interaction.response.send_message / defer return in discord.py 2.5+.
    Context.send reads `.resource` from it; None makes it fall back to
    interaction.original_response(), which we also stub."""
    resource = None
    message_id = None
    type = None


class _ConsoleResponse:
    def __init__(self, sink: list):
        self._sink = sink
        self._done = False
        self.needs_form = False

    def is_done(self) -> bool:
        return self._done

    async def defer(self, *args, **kwargs):
        self._done = True
        return _StubCallback()

    async def send_message(self, content=None, *, embed=None, embeds=None, **kwargs):
        self._done = True
        _record_reply(self._sink, content, embed, embeds)
        return _StubCallback()

    async def edit_message(self, content=None, *, embed=None, embeds=None, **kwargs):
        self._done = True
        _record_reply(self._sink, content, embed, embeds)
        return _StubCallback()

    async def send_modal(self, modal=None, *args, **kwargs):
        self._done = True
        self.needs_form = True
        self._sink.append(MODAL_NOTE)
        return _StubCallback()


class _ConsoleFollowup:
    def __init__(self, sink: list):
        self._sink = sink

    async def send(self, content=None, *, embed=None, embeds=None, **kwargs):
        _record_reply(self._sink, content, embed, embeds)
        return _StubMessage(self._sink)

    async def edit_message(self, *args, **kwargs):
        return _StubMessage(self._sink)


def _record_reply(sink: list, content, embed, embeds):
    parts = []
    if content:
        parts.append(str(content))
    for e in ([embed] if embed else []) + list(embeds or []):
        lines = [x for x in (getattr(e, "title", None), getattr(e, "description", None)) if x]
        for f in getattr(e, "fields", []) or []:
            lines.append(f"{f.name}: {f.value}")
        if lines:
            parts.append("\n".join(lines))
    if parts:
        sink.append("\n".join(parts))


class ConsoleInteraction(discord.Interaction):
    """A real discord.Interaction whose replies go into `sink` instead of Discord."""

    def __init__(self, *, data, state, sink: list):
        super().__init__(data=data, state=state)
        self._console_response = _ConsoleResponse(sink)
        self._console_followup = _ConsoleFollowup(sink)

    @property
    def response(self):
        return self._console_response

    @property
    def followup(self):
        return self._console_followup

    async def original_response(self):
        return _StubMessage(self._console_response._sink)

    async def edit_original_response(self, *, content=None, embed=None, embeds=None, **kwargs):
        _record_reply(self._console_response._sink, content, embed, embeds)
        return _StubMessage(self._console_response._sink)

    async def delete_original_response(self):
        return None


# ---------------------------------------------------------------------------
# Option coercion: text -> the value Discord would have sent
# ---------------------------------------------------------------------------
def option_value(param, raw: str, guild: discord.Guild):
    """Returns (value, resolved_entry_or_None)."""
    t = param.type.name
    if t == "integer":
        return int(raw), None
    if t == "number":
        return float(raw), None
    if t == "boolean":
        return raw.strip().lower() in ("1", "true", "yes", "on"), None
    if t in ("user", "member", "mentionable"):
        uid = int(raw)
        m = guild.get_member(uid)
        if m is None:
            raise ValueError(f"No member with ID {uid} in this server.")
        return str(uid), ("members", m)
    if t == "role":
        rid = int(raw)
        r = guild.get_role(rid)
        if r is None:
            raise ValueError(f"No role with ID {rid} in this server.")
        return str(rid), ("roles", r)
    if t == "channel":
        cid = int(raw)
        c = guild.get_channel(cid)
        if c is None:
            raise ValueError(f"No channel with ID {cid} in this server.")
        return str(cid), ("channels", c)
    return raw, None


def resolved_entry(obj_kind: str, obj) -> dict:
    if obj_kind == "members":
        return {"id": str(obj.id), "joined_at": obj.joined_at.isoformat() if obj.joined_at else None,
                "roles": [str(r.id) for r in obj.roles], "deaf": False, "mute": False,
                "flags": 0, "nick": obj.nick, "avatar": None, "banner": None,
                "premium_since": obj.premium_since.isoformat() if obj.premium_since else None,
                "pending": False,
                "communication_disabled_until": obj.timed_out_until.isoformat() if obj.timed_out_until else None,
                "user": {"id": str(obj.id), "username": obj.name, "discriminator": "0",
                         "avatar": None, "bot": obj.bot,
                         "flags": 0, "public_flags": 0, "global_name": None}}
    if obj_kind == "roles":
        return {"id": str(obj.id), "name": obj.name, "color": obj.color.value, "hoist": obj.hoist,
                "position": obj.position, "permissions": str(obj.permissions.value),
                "managed": obj.managed, "mentionable": obj.mentionable}
    return {"id": str(obj.id), "name": obj.name, "type": obj.type.value,
            "permissions": "0", "parent_id": str(obj.category_id) if getattr(obj, "category_id", None) else None}


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------
def list_app_commands(bot) -> list:
    """Every slash / hybrid command in the bot's tree, as
    [{"name", "brief", "params": [{"name", "required", "type", "description"}]}].
    Includes subcommands (qualified names like 'ticket close')."""
    out = []
    for cmd in bot.tree.walk_commands():
        if isinstance(cmd, app_commands.Group):
            continue  # groups themselves aren't runnable
        if not isinstance(cmd, app_commands.Command):
            continue
        params = []
        needs_file = False
        for p in cmd.parameters:
            tname = p.type.name if hasattr(p.type, "name") else str(p.type)
            if tname == "attachment" and p.required:
                needs_file = True
            params.append({
                "name": p.name,
                "required": bool(p.required),
                "type": p.type.name if hasattr(p.type, "name") else str(p.type),
                "description": (p.description or "")[:160],
            })
        out.append({
            "name": cmd.qualified_name,
            "brief": (cmd.description or "")[:200],
            "params": params,
            "runnable": not needs_file,   # a required file upload can't be sent from chat
        })
    out.sort(key=lambda c: c["name"])
    return out


async def run_command(bot, *, guild_id: int, channel_id: int,
                      command: str, options: Optional[dict] = None,
                      member: Optional[discord.Member] = None,
                      run_as_bot: bool = False) -> dict:
    """Run one slash command programmatically. Returns {"ok": bool, "reply": str}.

    `member` = run as this member (their roles/permissions are visible inside
    the command body). `run_as_bot` = run as the bot itself (full permissions,
    same as the /admin Console). Exactly one of them should be set; if both
    are passed, member wins.
    """
    options = options or {}
    guild = bot.get_guild(int(guild_id))
    if guild is None:
        return {"ok": False, "reply": "I can't see that server."}

    # Resolve the channel
    ch = guild.get_channel_or_thread(int(channel_id)) if str(channel_id).isdigit() else None
    if ch is None:
        # fall back to the system channel or first writable text channel
        ch = guild.system_channel or next(
            (c for c in guild.text_channels if c.permissions_for(guild.me).send_messages), None)
    if ch is None:
        return {"ok": False, "reply": "I couldn't find a channel to run that in."}

    # Resolve the command from the tree
    cmd = next((c for c in bot.tree.walk_commands()
                if isinstance(c, app_commands.Command) and c.qualified_name == command), None)
    if cmd is None:
        return {"ok": False, "reply": f"I don't have a command called `/{command}`."}

    # Decide who's running it
    if member is not None:
        try:
            member = await guild.fetch_member(int(getattr(member, "id", member) or 0))
        except Exception:
            return {"ok": False, "reply": "I couldn't find that member."}
        runner = member
    else:
        runner = guild.me  # the bot

    # Build the option payload + resolved entities
    opts, resolved = [], {"users": {}, "members": {}, "roles": {}, "channels": {}}
    try:
        for p in cmd.parameters:
            raw = options.get(p.name)
            if raw is None or str(raw).strip() == "":
                if p.required and p.type.name == "attachment":
                    return {"ok": False, "reply": f"/{command} needs a file upload ({p.name}), "
                                                  "which can't be sent from chat. Run it as a slash command."}
                if p.required:
                    return {"ok": False, "reply": f"Missing required option: {p.name}."}
                continue
            value, res = option_value(p, str(raw).strip(), guild)
            opts.append({"name": p.name, "type": p.type.value, "value": value})
            if res:
                kind, obj = res
                resolved[kind][str(obj.id)] = resolved_entry(kind, obj)
                if kind == "members":
                    resolved["users"][str(obj.id)] = resolved_entry("members", obj)["user"]
    except (ValueError, TypeError) as e:
        return {"ok": False, "reply": f"Bad option: {e}"}

    # Rebuild the nesting Discord uses for subcommands / subcommand groups
    chain, n = [], cmd.parent
    while n is not None:
        chain.append(n)
        n = n.parent
    current = {"name": cmd.name, "type": 1, "options": opts}
    for g in chain[:-1]:
        current = {"name": g.name, "type": 2, "options": [current]}
    top_name = chain[-1].name if chain else cmd.name
    data_options = [current] if chain else opts

    member_payload = {
        "user": {"id": str(runner.id), "username": runner.name,
                 "discriminator": "0", "avatar": None, "bot": runner.bot,
                 "flags": 0, "public_flags": 0, "global_name": None},
        "roles": [str(r.id) for r in runner.roles if r.id != guild.id],
        "joined_at": runner.joined_at.isoformat() if getattr(runner, "joined_at", None) else None,
        "deaf": False, "mute": False, "flags": 0,
        "permissions": str(runner.guild_permissions.value),
    }
    fake_id = str(int(time.time() * 1000) << 22)
    raw_payload = {
        "id": fake_id, "application_id": str(bot.application_id or bot.user.id),
        "type": 2, "token": "console", "version": 1, "flags": 0,
        "attachment_size_limit": 26214400, "entitlements": [],
        "authorizing_integration_owners": {}, "app_permissions": "0",
        "guild_id": str(guild.id), "channel_id": str(ch.id),
        "channel": {"id": str(ch.id), "type": ch.type.value, "name": getattr(ch, "name", ""),
                    "permissions": "0",
                    "parent_id": str(ch.category_id) if getattr(ch, "category_id", None) else None},
        "guild_locale": "en-US", "locale": "en-US",
        "member": member_payload,
        "data": {"id": str(getattr(cmd, "id", None) or 0), "name": top_name, "type": 1,
                 "guild_id": str(guild.id), "options": data_options, "resolved": resolved},
    }

    sink: list = []
    token = console_bypass.set(True)
    try:
        interaction = ConsoleInteraction(data=raw_payload, state=bot._connection, sink=sink)
        await asyncio.wait_for(bot.tree._call(interaction), TIMEOUT)
    except asyncio.TimeoutError:
        return {"ok": False, "reply": f"Still running after {TIMEOUT}s. It may still finish."}
    except Exception as e:  # noqa: BLE001
        logger.warning("console_runner run /%s in %s failed: %s", command, guild.id, e)
        return {"ok": False, "reply": f"Error running /{command}: {type(e).__name__}: {str(e)[:300]}"}
    finally:
        console_bypass.reset(token)

    reply = "\n\n".join(sink).strip()
    if not reply:
        reply = "(no reply)"
    return {"ok": True, "reply": reply[:OUTPUT_MAX]}
