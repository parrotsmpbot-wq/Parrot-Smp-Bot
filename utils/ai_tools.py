"""
Tool definitions exposed to the LLM in the AI chat cog.

Each tool here has:
  - a JSON schema (sent to the model as the `tools` array),
  - an async executor (called by utils/llm.run_tool_loop with the parsed args).

Tools:
  - web_search          : Tavily search (only if a Tavily key is configured)
  - server_summary      : a structured snapshot of the current server
  - open_tickets        : the server's open tickets
  - market_listings     : the server's open market listings
  - schematics          : the staff schematic registry (records by SN + points board)
  - list_commands       : every command the bot has, that the AI can run
  - run_command         : run one command as the person talking to the AI
  - remember            : save a short fact about the user
  - forget              : drop a remembered fact by id

`run_command` goes through utils/ai_actions, which checks the Command Permissions
rule for the real person (admins and the bot owner can run everything) and then runs
the command as them.
"""
import json
from typing import Awaitable, Callable

from utils import ai_actions, ai_data, llm, memory
from utils.log import get_logger

logger = get_logger(__name__)


def build_tools(*, search_enabled: bool) -> list:
    tools = []
    if search_enabled:
        tools.append(llm.WEB_SEARCH_TOOL)
    tools.extend([
        {
            "type": "function",
            "function": {
                "name": "server_summary",
                "description": "Get a structured snapshot of this server: open tickets, vouches, "
                               "builds queue, market, top XP. No arguments.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "open_tickets",
                "description": "List this server's open tickets (newest first, up to 25). "
                               "No arguments.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "market_listings",
                "description": "List this server's open market listings (newest first, up to 25). "
                               "No arguments.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "schematics",
                "description": "Look up the staff schematic registry: records with their SN (OUR "
                               "number, what /schematic edit and /schematic delete take), title, "
                               "creator, the file's original SN (a different number it arrived "
                               "with), points and who forwarded it, plus the points board. Pass "
                               "'query' (an SN number, or words from the title/creator/file) to "
                               "search; no query = the newest records. Only the server owner and "
                               "the schematic staff role can see it.",
                "parameters": {"type": "object",
                               "properties": {"query": {"type": "string",
                                                        "description": "An SN number or title words."}},
                               "required": []},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "list_commands",
                "description": "List the commands this person can use. Without 'query' you get "
                               "names + one-line descriptions of all of them. With 'query' (a word "
                               "like 'ticket' or 'ban') you get the matching commands with their "
                               "parameters (name, required, type, description). Call it with a "
                               "query before run_command if you don't know the exact options. "
                               "Commands with runnable=false need a file upload and can't be run.",
                "parameters": {"type": "object",
                               "properties": {"query": {"type": "string",
                                                        "description": "Word to search command names/descriptions."}},
                               "required": []},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "run_command",
                "description": "Run a bot command on behalf of the person talking to you. "
                               "It runs as them, with the same permissions they would have typing "
                               "the slash command (the server owner can run all). Commands that need "
                               "a file upload or open a pop-up form can't be run from chat: tell "
                               "the person to run those themselves. Risky commands (bans, kicks, mutes, "
                               "role changes, deletes, locks...) are NOT run on the first call: it "
                               "returns needs_confirmation, you tell the person exactly what you'd do "
                               "and ask them to reply yes, then call run_command again. Call "
                               "list_commands with a query first if you're unsure of the exact name "
                               "or options.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {
                            "type": "string",
                            "description": "The command's qualified slash name, e.g. 'ticket close', "
                                           "'market sell', 'rank', 'bm panel'. Use list_commands to "
                                           "find the exact name.",
                        },
                        "options": {
                            "type": "object",
                            "description": "An object mapping each option name to its value as a "
                                           "string. Example: {\"reason\": \"spam\", \"member\": "
                                           "\"123456789012345678\"}. Member/role/channel options "
                                           "take a Discord ID (digits). Boolean options take 'true' "
                                           "or 'false'. Skip optional options you don't need.",
                            "additionalProperties": {"type": "string"},
                        },
                    },
                    "required": ["command"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "remember",
                "description": "Remember a short fact about the person talking to you (per server, per user). "
                               "Use this only for things they explicitly ask you to remember.",
                "parameters": {
                    "type": "object",
                    "properties": {"text": {"type": "string", "description": "The fact, in your words."}},
                    "required": ["text"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "forget",
                "description": "Forget a remembered fact by its id (the id is in the memory block).",
                "parameters": {
                    "type": "object",
                    "properties": {"fact_id": {"type": "string"}},
                    "required": ["fact_id"],
                },
            },
        },
    ])
    return tools


def make_executor(bot, *, guild_id: int, channel_id: int, member_id: int,
                  search_enabled: bool, trigger_message_id: int = 0, trigger_text: str = "") -> Callable[[str, dict], Awaitable[dict]]:
    """Return an async `execute(name, args) -> dict` closure bound to the caller."""

    async def execute(name: str, args: dict) -> dict:
        name = (name or "").strip()
        try:
            if name == "web_search":
                if not search_enabled:
                    return {"error": "Web search is switched off in this server."}
                if not llm.search_configured():
                    return {"error": "Web search isn't configured (no Tavily key)."}
                return llm.web_search(args.get("query", ""))
            if name == "server_summary":
                return await ai_data.server_summary(guild_id)
            if name == "open_tickets":
                # Private ticket data: the owner sees all, everyone else only their own tickets.
                _g, _m = await ai_actions._member(bot, guild_id, member_id)
                full = _m is not None and await ai_actions._is_privileged(bot, _m)
                rows = await ai_data.open_tickets(guild_id, None if full else member_id)
                return {"tickets": rows, **({} if full else {"note": "Only tickets you opened or claimed are shown."})}
            if name == "schematics":
                from utils import schematic_points as sp
                from database.mongo import get_db
                _g, _m = await ai_actions._member(bot, guild_id, member_id)
                if _m is None:
                    return {"error": "I couldn't find that member."}
                cfg = await get_db()["schematic_settings"].find_one({"_id": str(guild_id)}) or {}
                if not sp.may_manage(cfg, [r.id for r in _m.roles],
                                     bypass=await ai_actions._is_privileged(bot, _m)):
                    return {"error": "Only the server owner or the schematic staff role can see the "
                                     "schematic records."}
                return await ai_data.schematic_records(guild_id, args.get("query", ""))
            if name == "market_listings":
                return {"listings": await ai_data.market_listings(guild_id)}
            if name == "list_commands":
                cmds = await ai_actions.list_commands(bot, guild_id=guild_id, member_id=member_id)
                q = (args.get("query") or "").strip().lower()
                if q:
                    hits = [c for c in cmds if q in c["name"].lower() or q in (c["brief"] or "").lower()]
                    return {"commands": hits[:25], "count": len(hits)}
                return {"commands": [{"name": c["name"], "brief": c["brief"][:80],
                                      "runnable": c["runnable"],
                                      "allowed": c.get("allowed", True)} for c in cmds],
                        "count": len(cmds),
                        "hint": "Call again with a query to see a command's options."}
            if name == "run_command":
                return await ai_actions.run_command(
                    bot,
                    guild_id=guild_id, channel_id=channel_id, member_id=member_id,
                    command=args.get("command", ""),
                    options=args.get("options") or {},
                    trigger_message_id=trigger_message_id, trigger_text=trigger_text,
                )
            if name == "remember":
                doc = await memory.add_fact(guild_id, member_id, args.get("text", ""))
                return {"ok": bool(doc), "fact_id": doc["id"] if doc else None}
            if name == "forget":
                ok = await memory.forget_fact(guild_id, member_id, args.get("fact_id", ""))
                return {"ok": ok}
            return {"error": f"Unknown tool: {name}"}
        except Exception as e:  # noqa: BLE001
            logger.warning("ai_tools execute(%s): %s", name, e)
            return {"error": f"{type(e).__name__}: {str(e)[:200]}"}

    return execute
