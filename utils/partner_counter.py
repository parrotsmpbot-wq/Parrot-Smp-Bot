"""
Partner counter logic (no Discord objects, so it is easy to test).

Every Discord invite link posted in the picked channel by a member with the picked role counts
1 point. A message with several invite links counts each one. Counts reset only from the dashboard.

Collections:
  partner_settings  {_id: guild_id, channel_id: str, role_id: str, command_role_id: str,
                     max_links: int, halve_over_cap: bool}
                    channel_id "" = counting off. command_role_id "" = admins + Manage Server only.
  partner_counts    {guild_id, user_id, count}   unique: (guild_id, user_id)
"""
import math
import re
from typing import Iterable, Optional

POINTS_PER_LINK = 1
LIST_SIZE = 10          # dashboard preview
MAX_LINES = 40          # lines in the Discord embed

# discord.gg/<code>, discord.com/invite/<code>, discordapp.com/invite/<code>
INVITE_RE = re.compile(r"(?:discord\.gg|discord(?:app)?\.com/invite)/[A-Za-z0-9-]+", re.IGNORECASE)


def count_invites(text: Optional[str]) -> int:
    """How many invite links are in the text. Each occurrence counts, so two links in one message = 2."""
    if not text:
        return 0
    return len(INVITE_RE.findall(text))


def links_to_count(links: int, cap: Optional[int], halve: bool) -> int:
    """How many partners one message is worth. Only messages above the cap are changed:
    halve on = half the links, rounded up (15 -> 8); halve off = the cap. No cap = every link counts."""
    if not cap or links <= cap:
        return links
    if halve:
        return math.ceil(links / 2)
    return cap


def may_use_command(settings: Optional[dict], member_role_ids: Iterable, is_admin: bool,
                    is_manage_guild: bool, bypass: bool = False) -> bool:
    """Admins, Manage Server, the owner bypass, or the picked role. With no role set only the first three count."""
    if bypass or is_admin or is_manage_guild:
        return True
    rid = str((settings or {}).get("command_role_id") or "").strip()
    return rid.isdigit() and rid in {str(r) for r in member_role_ids}


def render_list(rows: list, limit: int = MAX_LINES) -> str:
    """rows: [(user_id, count)] already sorted. Returns one line per member."""
    lines = [f"{i}. <@{uid}> — {cnt} partner{'' if cnt == 1 else 's'}"
             for i, (uid, cnt) in enumerate(rows[:limit], 1)]
    if len(rows) > limit:
        lines.append(f"…and {len(rows) - limit} more")
    return "\n".join(lines) if lines else "Nobody has any partners yet."


def sort_rows(rows: list) -> list:
    """Most partners first; ties keep user ID order for a stable list."""
    return sorted(rows, key=lambda r: (-r[1], str(r[0])))
