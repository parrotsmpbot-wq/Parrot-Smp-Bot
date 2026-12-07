"""Branding for the whole site — name, logo, favicon.

This is the ONE file you edit when you resell or rename the bot.

WHAT TO DO
----------
1. Set NAME below to whatever you want shown everywhere on the site
   (page titles, sidebar, landing page, login page, privacy/terms, etc.).
   Leave it empty ("") to use the default: "ParrotSMP Bot".

2. Replace the file dashboard/static/logo.png with your own logo. That one
   file is used as BOTH the in-page logo and the favicon by default. You
   don't have to touch any code or any template.

3. (Optional) If you want different files for the in-page logo and the
   favicon, drop both into dashboard/static/ and set LOGO_FILE and
   FAVICON_FILE below to their filenames. Both must live in
   dashboard/static/.

That's it. Every page picks the new name + logo + favicon up on the next
request — no restart needed (templates read these values at render time).
"""
import os

# ─── Edit these three lines ────────────────────────────────────────────────
NAME = os.getenv("BOT_NAME", "ParrotSMP Bot").strip()   # shown everywhere; "" = default below
LOGO_FILE = os.getenv("BOT_LOGO_FILE", "logo.png").strip() or "logo.png"
FAVICON_FILE = os.getenv("BOT_FAVICON_FILE", "logo.png").strip() or "logo.png"
# ────────────────────────────────────────────────────────────────────────────

# ─── Private bot (one server only) ─────────────────────────────────────────
# Set GUILD_ID (in .env / Railway variables) to the ID of YOUR server and the bot becomes
# private: it leaves every other server, ignores commands anywhere else, refuses invites to
# new servers, hides every "Add to Discord" button, and the dashboard only opens that server.
# Leave GUILD_ID empty and nothing changes (public bot).
# BOT_PRIVATE=false switches private mode off even when GUILD_ID is set.
#
# One thing code can't do: Discord's own "Add App" button on the bot's profile. Turn it off in
# the Developer Portal -> your app -> Installation (Install Link: None) and Bot (untick
# "Public Bot").
GUILD_ID_RAW = os.getenv("GUILD_ID", "").strip()
_PRIVATE_FLAG = os.getenv("BOT_PRIVATE", "").strip().lower()
# ────────────────────────────────────────────────────────────────────────────

DEFAULT_NAME = "ParrotSMP Bot"


def guild_id():
    """The one allowed server ID as an int, or None when GUILD_ID is empty/invalid."""
    return int(GUILD_ID_RAW) if GUILD_ID_RAW.isdigit() else None


def private() -> bool:
    """True when the bot is locked to the single server in GUILD_ID."""
    if _PRIVATE_FLAG in ("0", "false", "no", "off"):
        return False
    return guild_id() is not None


def guild_allowed(gid) -> bool:
    """May the bot work in this server? Always True for a public bot."""
    if not private():
        return True
    try:
        return int(gid) == guild_id()
    except (TypeError, ValueError):
        return False


def name() -> str:
    """The bot's display name (defaults to 'Pixel Bot' when NAME is empty)."""
    return NAME or DEFAULT_NAME


def logo_url() -> str:
    """URL path for the in-page logo, e.g. /static/logo.png."""
    return f"/static/{LOGO_FILE}"


def favicon_url() -> str:
    """URL path for the favicon, e.g. /static/logo.png."""
    return f"/static/{FAVICON_FILE}"
