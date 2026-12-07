"""
Pure helpers for the status-role cog (no Discord, no database), so they are easy to test.
"""
from datetime import datetime, timezone

DESC_LIMIT = 3900          # embed descriptions max out at 4096 characters

# What earns the role: the custom status text, the server tag (Discord "primary guild"), or either one.
MODES = ("status", "tag", "either")
MODE_NAMES = {"status": "Custom status contains the text",
              "tag": "Wears this server's tag",
              "either": "Status text OR server tag"}


def normalize_mode(mode) -> str:
    mode = (mode or "status").strip().lower()
    return mode if mode in MODES else "status"


def needs_text(mode) -> bool:
    return normalize_mode(mode) in ("status", "either")


def uses_status(mode) -> bool:
    return normalize_mode(mode) in ("status", "either")


def uses_tag(mode) -> bool:
    return normalize_mode(mode) in ("tag", "either")


def mode_label(mode) -> str:
    return {"status": "the status", "tag": "the server tag", "either": "the status or tag"}[normalize_mode(mode)]


def tag_matches(primary_guild, wanted, home_guild_id) -> bool:
    """True when the member shows the wanted server tag. `primary_guild` is discord.py's PrimaryGuild (or None).
    `wanted` is what the dashboard saved: a tag text like "PXL" (case-insensitive), a server ID (digits),
    or empty = THIS server's tag. identity_enabled can be None (tag not re-confirmed) - treated as 'not showing it'."""
    if primary_guild is None or getattr(primary_guild, "identity_enabled", None) is not True:
        return False
    wanted = (wanted or "").strip()
    if not wanted:
        return getattr(primary_guild, "id", None) == int(home_guild_id)
    if wanted.isdigit():
        return getattr(primary_guild, "id", None) == int(wanted)
    return (getattr(primary_guild, "tag", None) or "").strip().casefold() == wanted.casefold()


def entry_loadable(entry: dict) -> bool:
    """An entry the bot should act on: enabled, has a role, and has the text/tag its mode needs."""
    mode = normalize_mode(entry.get("mode"))
    return bool(entry.get("role_id")) and entry.get("enabled", True) is not False and \
        (bool(entry.get("text")) or not needs_text(mode))


LEGACY_KEYS = ("role_id", "text", "mode", "enabled", "active", "removed")


def legacy_to_entries(doc: dict):
    """Old settings had ONE status role at the top of the doc. Returns the new `entries` list for it,
    or None when the doc is already in the new shape (or has nothing to migrate)."""
    if doc.get("entries") is not None or not doc.get("role_id"):
        return None
    return [{"id": "default", "name": "Status role", "role_id": doc.get("role_id"),
             "mode": normalize_mode(doc.get("mode")), "text": doc.get("text") or "", "tag": "",
             "enabled": doc.get("enabled", True) is not False,
             "active": doc.get("active") or {}, "removed": doc.get("removed") or {}}]


def decide(mode, status_known: bool, status_has: bool, tag_has: bool):
    """Should the member hold the role? -> True / False, or None when we can't tell (leave things as they are).
    An offline/invisible member hides their custom status from bots, so 'no status seen' is not a removal;
    the server tag, however, is visible whatever their online state."""
    mode = normalize_mode(mode)
    if uses_tag(mode) and tag_has:
        return True
    if uses_status(mode) and status_known and status_has:
        return True
    if uses_status(mode) and not status_known:
        return None
    return False


def as_utc(dt):
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def format_duration(seconds) -> str:
    """3725 -> '1h 2m', 600 -> '10m', 20 -> '<1m'. Hours are never rolled into days."""
    s = max(0, int(seconds or 0))
    h, rem = divmod(s, 3600)
    m = rem // 60
    if h == 0:
        return f"{m}m" if m else "<1m"
    return f"{h:,}h {m}m"


def status_matches(status_text, needle) -> bool:
    """True when the member's custom status contains the configured text (case-insensitive)."""
    needle = (needle or "").strip().casefold()
    return bool(needle) and needle in (status_text or "").casefold()


def _fit(lines, total, noun="members"):
    out, size = [], 0
    for i, line in enumerate(lines):
        if size + len(line) + 1 > DESC_LIMIT:
            out.append(f"…and {total - i} more {noun}")
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)


def active_description(rows, now=None) -> str:
    """rows: [{'user_id', 'since'}] -> longest holders first, with live hours."""
    now = as_utc(now) or datetime.now(timezone.utc)
    rows = sorted(rows, key=lambda r: as_utc(r["since"]))
    if not rows:
        return "Nobody has the status right now."
    lines = []
    for i, r in enumerate(rows, 1):
        since = as_utc(r["since"])
        secs = (now - since).total_seconds()
        lines.append(f"`{i}.` <@{r['user_id']}> — **{format_duration(secs)}** · since <t:{int(since.timestamp())}:d>")
    return _fit(lines, len(rows))


def removed_description(rows) -> str:
    """rows: [{'user_id', 'removed_at', 'duration_seconds'}] newest removal first."""
    rows = sorted(rows, key=lambda r: as_utc(r["removed_at"]), reverse=True)
    if not rows:
        return "Nobody has removed the status yet."
    lines = []
    for r in rows:
        at = as_utc(r["removed_at"])
        lines.append(f"<@{r['user_id']}> — had it **{format_duration(r.get('duration_seconds'))}** · "
                     f"removed <t:{int(at.timestamp())}:R>")
    return _fit(lines, len(rows))
