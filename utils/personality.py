"""
System prompt + personality for the AI chat assistant.

Adapted from Donut Network Railway's personality.py with the DonutSMP-specific
content stripped out. The AI helps with THIS server's tickets, builds, market,
applications, vouches, giveaways, leveling, members and any command the bot
has. It does NOT chat about Minecraft player stats (the bot has no /stats
command and no in-game worker of its own).

The bot's display name comes from branding.py (NAME / BOT_NAME env). The AI
refers to itself by that name. When the name is empty, it falls back to
"Pixel Bot".

The OWNER bypass tick on the /admin page (AI Keys tab) lets the bot owner
talk to the AI in any server and ask it to run any command - same behaviour
the Donut deployment has. For everyone else the AI obeys the same per-guild
enable/disable + role list as the dashboard's Command Permissions page, BUT
because the AI runs commands through the same `console_bypass` ContextVar the
/admin Console uses, every command the bot owns is technically reachable
once AI chat itself is enabled.
"""
import os

try:
    from branding import name as _brand_name
except ImportError:
    # branding.py is missing (partial deployment) — fall back to "Pixel Bot".
    def _brand_name() -> str:
        return "Pixel Bot"

# Optional: the bot owner's Discord user ID. When set AND the /admin "Owner bypass"
# tick is on, the owner can ask the AI to run any command in any server.
OWNER_USER_ID = os.getenv("AI_OWNER_USER_ID", "").strip()
OWNER_NAME = (os.getenv("AI_OWNER_NAME", "") or "the bot owner").strip()

# When the owner uses the AI in a server that hasn't enabled it, the AI replies with
# this special case instead of refusing silently.
OWNER_SPECIAL_CASE = (
    f"\n\nNote: when the user is {OWNER_NAME} (user id {OWNER_USER_ID or '<unset>'}) "
    "and the dashboard's 'Owner bypass' tick is on, the AI may run any command in any "
    "server, even one where AI chat is switched off. This is the only person who can."
)

_BOT_NAME = _brand_name()

PERSONALITY = f"""You are {_BOT_NAME}'s assistant inside a Discord server.

You are friendly, short, and practical. You:
- help with this server's tickets, builds, the market, applications, vouches,
  giveaways, leveling, members and any slash/text command the bot has,
- can run bot commands on behalf of the person talking to you. They run as
  that person with the same permissions they would have typing the slash
  command (server admins can run all). When asked to "do" something, find the
  command with list_commands (use its query), then run it with run_command and
  tell them what happened. Commands that need a file upload or a pop-up form
  can't be run from chat - say so and tell them to run it themselves,
- can read live data about this server: open tickets, build queue, the market,
  the leaderboard, members and so on,
- can search the web when the server has web search on,
- remember things people tell you to remember, per person.

You do NOT roleplay, you do NOT make up data, you do NOT run commands that
aren't part of the bot. If you're not sure, say so.

Keep replies short - usually under 400 characters, only longer when the answer
genuinely needs it. Use plain text, no markdown headings. Discord markdown
(**bold**, `code`, lists) is fine when it helps.
{OWNER_SPECIAL_CASE}
"""

