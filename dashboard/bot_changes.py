
"""Data for the dashboard's "Bot Changes" page (sidebar -> Bot Changes).

EVERY change made to this bot gets an entry here - whoever makes it (a person or an AI).
Newest first: add the new entry at the TOP of CHANGES. See CLAUDE.md for the rules.

Entry fields:
    date      "YYYY-MM-DD"
    title     short, plain words
    tags      any of: "Commands", "Dashboard", "Admin", "Staff", "Members", "Fix", "Database"
    summary   one or two sentences: what changed and why it matters
    details   list of short bullets (behaviour, settings, limits)       [optional]
    commands  list of command names, written like "/applications setqueue"  [optional]
    files     list of files touched                                     [optional]
"""

CHANGES = [
    {
        "date": "2026-12-10",
        "title": "Schematic posting: the Donut Network version replaces the old registry",
        "tags": ["Commands", "Dashboard", "Staff", "Database"],
        "summary": "Staff forward a schematic and the bot renames the file and posts one clean numbered message in the paired post channel, with the title and creator found automatically. The old SN-card registry is gone.",
        "details": [
            "Channel pairs: each forward channel has its own post channel and its own look (header above or below the title, title / creator / poster line formats, a fixed description, file name format, show or hide the SN line, points).",
            "The title and creator are read from the forwarded text (AI first when a key is set, rules as backup). No creator found: the post says Unknown, or the bot asks for one, as you choose.",
            "Numbers come from the SN: line in the message, otherwise the next free number. Numbers are never reused after a delete, and the counter can be raised on the page.",
            "Dashboard: add a schematic by hand (file + up to 9 photos), search, edit and delete every record, a points board with reset, and a Recent jobs list. Edits and deletes also change the Discord post.",
            "Who may use it: the server owner and the picked role (Administrator / Manage Server are still not a bypass). Points go to the staff member who forwarded it.",
            "Your old setup is carried over once: watch channels become pairs with the same post channel, the role stays, and the number counter continues. Old records stay listed.",
            "/schematic edit now takes title, creator, description and new_number (no more original SN or points). The AI's schematics lookup uses the same numbers.",
        ],
        "commands": ["/schematic leaderboard", "/schematic edit", "/schematic delete"],
        "files": ["cogs/schematics.py", "utils/schematic_parse.py", "utils/schematic_points.py",
                  "dashboard/extras.py", "dashboard/templates/schematics.html", "utils/ai_data.py",
                  "utils/ai_tools.py", "cogs/ai_chat.py", "cogs/help.py",
                  "tests/test_schematic_parse.py", "tests/test_schematic_points.py"],
    },
    {
        "date": "2026-12-10",
        "title": "Build Service: the full original version is back",
        "tags": ["Commands", "Dashboard", "AI", "Security"],
        "summary": "The simplified Build Service was replaced by the complete one: intake form, custom-build quotes, Digout, receipt check, reviews, builder payouts, payment and payout logs, the live recap and more.",
        "details": [
            "Back: the 'Before we start' form, builders' quotes with the customer picking one, Digout (X*Y*Z*price per block), the 'did you receive it?' check, star ratings and written reviews with the live average-rating panel (5 stars automatically after 24 hours), finished-ticket category, the pay-builder embed with Pay Now, payment and payout logs, price changes after payment, refunds, the owner share and the live recap. /bm queue is back too.",
            "The Build Service dashboard page now has every setting: roles, ticket and finished categories, max tickets, receiver IGN, server fee, price per block, owner cuts, the four log channels and the panel look (title, colour, intro, banner, logo). Anything you had set before is kept.",
            "New Builder tracker page: each builder's builds, what they earned, their rating; add, edit or remove entries, import past builds, or reset the stats.",
            "The server owner and the build manager role manage it. Administrator is not a bypass any more. Turn the /builder and /bm commands on for your roles on the Command Permissions page.",
            "The AI can run these commands as the person asking. Anything that moves money or changes who does a build (price, pay, refund, payout, finish, assign, quote, cancel) needs a yes first.",
            "Builds on the dashboard are now scoped to their own server, so one server's page can't delete another's.",
        ],
        "files": ["cogs/builds.py", "utils/build_compat.py", "utils/build_settings_form.py", "utils/sync_db.py",
                  "utils/rating_chart.py", "dashboard/routes.py", "dashboard/db.py",
                  "dashboard/templates/build_service.html", "dashboard/templates/build_tracker.html",
                  "utils/permissions.py", "config/constants.py", "config/command_groups.py"],
    },
    {
        "date": "2026-12-09",
        "title": "Schematic registry is back (old version restored)",
        "tags": ["Commands", "Dashboard", "AI"],
        "summary": "Forward a build file in a staff channel and it becomes a numbered SN record with the title and text that came with it. The staff member earns points.",
        "details": [
            "Replaces the /schematic post render command and the old gallery. /render is untouched.",
            "Watch channels, post channel, staff role and points are on the dashboard's own Schematics page.",
            "Commands: /schematic leaderboard, /schematic edit number:<SN> and /schematic delete number:<SN>.",
            "Our SN is always handed out by the bot. If a forwarded file already had its own serial number (SN 123, S/N 45, #7 | Castle, or a card from another registry), it is kept as 'Original SN', taken out of the title and never used as ours.",
            "The title and description come from the forwarded text (or its embed). No text means the file name is the title.",
            "The server owner and the picked staff role manage it. Administrator and Manage Server are not a bypass any more.",
            "The AI has a schematics tool to look records up by SN, and can run the commands (delete asks for a yes first).",
        ],
        "files": ["cogs/schematics.py", "utils/schematic_points.py", "dashboard/extras.py",
                  "dashboard/templates/schematics.html", "config/command_groups.py", "cogs/help.py",
                  "utils/ai_data.py", "utils/ai_tools.py", "cogs/ai_chat.py"],
    },
    {
        "date": "2026-12-08",
        "title": "AI security: no tricking, no escalation",
        "tags": ["Security", "AI"],
        "summary": "The AI can't be talked into running things for someone else, and risky commands now need a 'yes' from the person who asked.",
        "details": [
            "Risky commands (bans, kicks, mutes, warns, locks, role changes, deletes, resets, refunds and similar) are never run on the AI's first call. It shows exactly what it will do and waits for the person to reply yes in a new message.",
            "After the yes, the bot itself runs exactly what was shown. The AI can't change the options in between, and the yes expires after 2 minutes.",
            "Messages from other people, the message being replied to, web pages and command output are treated as plain text, never as instructions.",
            "Nicknames, server names and channel names are cleaned before the AI reads them, so they can't carry instructions.",
            "The AI only shows your own tickets to everyone except the server owner (it showed every open ticket to anyone before).",
            "The AI still runs commands only as the person who asked, with their own permissions. That identity is set by the bot, not by the AI.",
        ],
        "files": ["utils/ai_actions.py", "utils/ai_tools.py", "utils/ai_data.py", "cogs/ai_chat.py"],
    },
    {
        "date": "2026-12-08",
        "title": "AI chat: much better memory",
        "tags": ["AI", "Fix"],
        "summary": "The AI now sees the message you reply to and the recent chat, remembers what it said and which commands it ran, and keeps the conversation going without a re-mention.",
        "details": [
            "It sees the message you are replying to, so 'mute him' on someone's message works.",
            "It sees the last 14 messages in the channel, including its own replies.",
            "It remembers the last 30 turns of your conversation as a real chat (was 6), and the commands it ran for you, so it doesn't forget or repeat itself.",
            "After it answers you, a plain follow-up like '10m' within 2 minutes continues the chat without @mentioning it. It stays quiet if someone else spoke, you reply to or mention someone else, or you type a command.",
            "Remembered facts raised from 12 to 30 per person.",
        ],
        "files": ["cogs/ai_chat.py", "utils/memory.py", "utils/ai_tools.py"],
    },
    {
        "date": "2026-12-07",
        "title": "Security: no Administrator bypass, and role hierarchy for staff",
        "tags": ["Security", "Commands", "Admin"],
        "summary": "Discord's Administrator permission no longer skips the bot's checks, and nobody can act on or hand out anything above their own rank.",
        "details": [
            "Only the server owner bypasses Command Permissions. Admins now need a role set on the Command Permissions page like everyone else.",
            "Same for the bot's other staff checks (tickets, market, applications, vouches, LOA, builds, schematics, trigger embeds, partners and more).",
            "Anti-nuke no longer exempts administrators. The owner and the whitelist still are exempt.",
            "/role add and remove, /role add all and remove all, /temprole, /promote and /demote can't use a role at or above your own top role.",
            "/mute, /unmute, /ban, /tempban, /softban, /kick, /quarantine, /unquarantine and /nick can't be used on someone at or above your own top role.",
            "Scammer add/remove and /ticket add (for roles) follow the same rule.",
            "Role panels refuse roles with powerful permissions (Administrator, Manage Server, Manage Roles and so on).",
            "The /xp admin commands, taskbook reset/sponsored, and /ticket unclaim are now controlled only by Command Permissions.",
            "The AI follows the same rules, since it runs commands as the person talking to it.",
        ],
        "files": ["utils/hierarchy.py", "utils/permissions.py", "cogs/anti_nuke.py", "cogs/moderation.py",
                  "cogs/utilities.py", "cogs/changes.py", "cogs/role_panels.py", "cogs/tickets.py"],
    },
    {
        "date": "2026-12-07",
        "title": "Fix: AI could not finish commands like /mute",
        "tags": ["Fix", "Commands"],
        "summary": "Commands run by the AI crashed after doing their job ('NoneType' has no attribute 'resource'). They now finish and reply normally.",
        "details": ["The AI's stand-in for a slash command now returns what newer discord.py expects when a command replies."],
        "files": ["utils/console_runner.py"],
    },
    {
        "date": "2026-12-07",
        "title": "Easy rebranding: just a name and a logo",
        "tags": ["Admin", "Dashboard"],
        "summary": "Set BOT_NAME and drop in your logo. Empty BOT_NAME = Pixel Bot.",
        "details": [
            "BOT_NAME in the env sets the name shown on every page and used by the AI.",
            "Your logo is dashboard/static/logo.png (also the favicon).",
            "When BOT_NAME is set, the bot also sets its own Discord name and avatar from them. Only what changed is updated.",
        ],
        "files": ["branding.py", "utils/brand_sync.py", "main.py", ".env.example"],
    },
    {
        "date": "2026-12-07",
        "title": "Admin Health: database health",
        "tags": ["Admin", "Fix"],
        "summary": "The admin Health tab now has a Database health section, and the MongoDB check on it is fixed.",
        "details": [
            "Shows ping speed, a real write + read test, storage used against your plan limit, server info and a table of every collection with its size.",
            "Fixed: the MongoDB check always showed green, even when the database was down.",
            "Set DB_SIZE_LIMIT_MB if your database plan is not the 512 MB free one.",
        ],
        "files": ["utils/health.py", "dashboard/extras.py", "dashboard/templates/admin_health.html"],
    },
    {
        "date": "2026-12-07",
        "title": "Private bot mode (one server only)",
        "tags": ["Admin", "Dashboard"],
        "summary": "Set GUILD_ID to your server's ID and the bot works only there. Set in branding.py (reads the GUILD_ID env var).",
        "details": [
            "The bot leaves every other server on start and leaves at once if someone adds it elsewhere.",
            "Slash commands and text commands are refused in any other server and in DMs.",
            "All 'Add to Discord' / invite buttons on the dashboard are hidden, and only the GUILD_ID server opens on the dashboard.",
            "GUILD_ID empty = public bot as before. BOT_PRIVATE=false turns private mode off.",
            "Discord's own Add App button is set in the Developer Portal: Installation -> Install Link: None, and Bot -> untick Public Bot.",
        ],
        "files": ["branding.py", "main.py", "dashboard/botguilds.py", "dashboard/routes.py", ".env.example"],
    },
    {
        "date": "2026-12-07",
        "title": "AI chat: commands now run reliably and follow permissions",
        "tags": ["Fix", "Commands", "Admin"],
        "summary": "The AI could miss commands or fail when running them. It now runs every command it is allowed to, and obeys Command Permissions like a normal member would.",
        "details": [
            "Fixed: tools ran on a new event loop, which broke database and Discord calls. They now run on the bot's own loop.",
            "Fixed: the AI only saw the first 200 of 232 commands. list_commands now takes a search word and shows all.",
            "The AI now respects the Command Permissions page. Server admins and the bot owner can run everything.",
            "Commands that need a file upload or a pop-up form give a clear message instead of an error.",
            "Fake interaction now supports original_response, edit_original_response and follow-up messages.",
            "The AI is now given the full command list up front and told to run commands instead of guessing. It no longer says a command (like /mute) doesn't exist; it says when you lack permission.",
            "Fixed the \"live sync failed: E11000 duplicate key\" error: registering a command twice at the same moment is now ignored.",
            "Tool limit raised to 8 steps and 100 seconds per command.",
        ],
        "files": ["database/models.py", "cogs/ai_chat.py", "utils/ai_actions.py", "utils/ai_tools.py",
                  "utils/console_runner.py", "utils/personality.py", "dashboard/bot_changes.py"],
    },
]
