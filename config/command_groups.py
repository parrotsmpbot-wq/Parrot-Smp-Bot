"""Which commands belong to the Members / Staff / Builder / Build Manager / Admin groups.

ONE source of truth, used by both /help (cogs/help.py) and the dashboard's Command
Permissions page, so the two can never disagree. To move a command to another group,
edit the lists below; anything not listed as Members or Staff is Admin (same as
/admin help). /tempban and /tempbans are deliberately NOT listed, so they are Admin commands
(listed under /admin help -> Moderation).

The Build Service adds two groups of its own: builder (the staff who take and deliver
builds) and build_manager (the people who run the build service). They appear as two
separate sections on the same Commands page, between Staff and Admin.
"""

# {help category: [command names]}  - the categories are the dropdown pages in /help.
MEMBER_COMMANDS = {
    "Members": ["rank", "leaderboard", "profile", "calc", "vouches view", "vouches top",
                "lookup", "report", "afk", "membercount"],
    "Info": ["serverinfo", "userinfo", "avatar", "banner", "ping", "botinfo"],
    "Utility": ["remindme", "translate", "rolelist", "spawnercalc", "render"],
    "Community": ["suggest", "giveaways", "ticketstatus",
                  "birthday set", "birthday view", "birthday remove",
                  "invites", "topinviters"],
    "Fun": ["coinflip", "roll", "8ball", "choose"],
}

STAFF_COMMANDS = {
    "Tickets": ["ticket rename", "ticket close", "ticket request-close", "ticket priority", "ticket add",
                "ticket remove", "ticket move", "ticket lookup"],
    "Moderation": ["mute", "unmute", "warn", "warns", "warnings remove", "clearwarns",
                   "ban", "unban", "kick", "softban", "purge", "lock", "unlock", "slowmode",
                   "history", "note add", "note list", "note remove"],
    "Staff tools": ["staffprofile", "suggestions approve", "suggestions deny"],
    "LOA": ["loa request", "loa end"],
    "Blacklists": ["blacklist add", "blacklist remove"],
    "Market": ["market sell", "market profile", "market sold", "market remove"],
    "Giveaways & polls": ["giveaway create", "giveaway membercount", "giveaway fastestfinger",
                          "giveaway guessflag", "giveaway guessthelanguage",
                          "giveaway doubleornothing",
                          "giveaway rps", "giveaway splitsteal",
                          "giveaway end", "giveaway reroll", "giveaway delete",
                          "poll create", "poll end"],
    "Build schematics": ["schematic leaderboard", "schematic edit", "schematic delete"],
}

BUILDER_COMMANDS = {
    "Building": ["builder claim", "builder unclaim", "builder finish", "builder info",
                 "builder rename", "builder close", "builder stats", "builder file",
                 "builder queue"],
    "Your account": ["builder ign set", "builder ign change", "builder ticket-ign"],
    "Help": ["bhelp"],
}

BUILD_MANAGER_COMMANDS = {
    "The panel": ["bm panel", "bm recap", "bm queue"],
    "Manage builds": ["bm assign", "bm unassign", "bm cancel-pay", "bm reset-quote",
                      "bm repost-quote", "bm skip-file"],
    "Prices": ["bm price set", "bm price more", "bm price less", "bm price cancel", "bm price force"],
    "Refunds": ["bm refund start", "bm refund cancel", "bm refund force"],
    "Force things": ["bm force pay", "bm force unpay", "bm force finish", "bm force builder-paid",
                     "bm force owner-paid"],
    "Accounts": ["bm ign set", "bm ign remove"],
    "Tickets": ["bm ticket add", "bm ticket remove", "bm ticket force-close"],
    "Quotes & payouts": ["bm quote add", "bm quote accept", "bm payout set", "bm payout more", "bm payout less", "bm payout cancel"],
    "Reviews": ["bm repost-review", "bm backfill-reviews"],
    "Market staff": ["market force"],
    "Help": ["bmhelp"],
}

# The help commands are hidden from the help lists but still need a group: ALL of them live
# under Admin on the Command Permissions page, whichever menu they open.
HELP_COMMAND_GROUPS = {
    "help": "admin",
    "staffhelp": "admin",
    "bhelp": "builder",
    "bmhelp": "build_manager",
    "admin": "admin",
    "admin help": "admin",
}

GROUP_ORDER = ("members", "staff", "builder", "build_manager", "admin")
GROUP_INFO = {
    "members": ("🙋", "Members", "Commands for everyone (the /help list)."),
    "staff": ("🛡️", "Staff", "Day-to-day staff commands (the /staffhelp list)."),
    "builder": ("🧱", "Builder", "Commands builders use to take and deliver builds (the /bhelp list)."),
    "build_manager": ("🛠️", "Build Manager", "Commands that run and control the build service (the /bmhelp list)."),
    "admin": ("⚙️", "Admin", "Setup and management commands (the /admin help list), plus the help commands themselves."),
}

_MEMBER_NAMES = {n for names in MEMBER_COMMANDS.values() for n in names}
_STAFF_NAMES = {n for names in STAFF_COMMANDS.values() for n in names}
_BUILDER_NAMES = {n for names in BUILDER_COMMANDS.values() for n in names}
_BUILD_MANAGER_NAMES = {n for names in BUILD_MANAGER_COMMANDS.values() for n in names}


def group_for(command_name: str) -> str:
    """'members' | 'staff' | 'builder' | 'build_manager' | 'admin' for a command's qualified name."""
    if command_name in HELP_COMMAND_GROUPS:
        return HELP_COMMAND_GROUPS[command_name]
    if command_name in _MEMBER_NAMES:
        return "members"
    if command_name in _STAFF_NAMES:
        return "staff"
    if command_name in _BUILDER_NAMES:
        return "builder"
    if command_name in _BUILD_MANAGER_NAMES:
        return "build_manager"
    return "admin"
