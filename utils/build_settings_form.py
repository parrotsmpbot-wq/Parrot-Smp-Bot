"""Reads and checks the dashboard's Build Service settings form (no Flask / Discord needed, so it
is easy to test). Produces exactly the fields cogs/builds.py reads from `build_settings`."""
import re

PAYOUT_FEE_PERCENT = 15
_IGN_RE = re.compile(r"\.?[A-Za-z0-9_]{1,24}")
_COLOR_RE = re.compile(r"#?([0-9a-fA-F]{6})")
PANEL_IMAGE_LIMITS = {"banner": 5 * 1024 * 1024, "logo": 2 * 1024 * 1024}
# Keys an earlier version of this page wrote. They are removed on save so a cleared field can't
# come back through the bot's fallback to them.
LEGACY_KEYS = ("ping_role_ids", "ticket_category_id", "overflow_category_ids", "panel_channel_id",
               "log_channel_id", "transcript_channel_id", "panel_image_url", "panel_footer", "verification")


def parse_amount(text, allow_zero=True):
    """'10k' -> 10000, '1.5m' -> 1500000, '1,000' -> 1000. '' / '0' -> 0 (if allowed). None if invalid."""
    text = str(text or "").strip()
    if text in ("", "0"):
        return 0 if allow_zero else None
    m = re.fullmatch(r"\$?\s*(\d[\d,]*(?:\.\d+)?)\s*([kmbt])?", text.lower())
    if not m:
        return None
    mult = {"": 1, "k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12}[m.group(2) or ""]
    val = round(float(m.group(1).replace(",", "")) * mult)
    return int(val) if val > 0 else None


def fmt_price(n) -> str:
    """1500000 -> $1.50M"""
    n = float(n or 0)
    for div, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= div:
            return f"${n / div:,.2f}{suf}"
    return f"${n:,.0f}"


def sniff_image(data: bytes):
    """(extension, mimetype) from the real bytes, or None if it isn't png / jpg / gif / webp."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png", "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg", "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif", "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    return None


def _idname(x):
    if isinstance(x, dict):
        return str(x.get("id", "")), str(x.get("name", ""))
    return str(getattr(x, "id", "")), str(getattr(x, "name", ""))


def _percent(text, default=None):
    """Whole number 0-100 from '15' / '15%'. `default` when empty. None when invalid."""
    t = str(text or "").strip().rstrip("%").strip()
    if t == "":
        return default
    try:
        v = float(t)
    except ValueError:
        return None
    return int(v) if 0 <= v <= 100 and v == int(v) else None


def parse_settings(form, categories, roles, channels):
    """(update, unset, error). `error` is a short code the page turns into a message; when it is
    set, nothing should be saved."""
    role_ids = {_idname(r)[0] for r in roles}
    chan_ids = {_idname(c)[0] for c in channels}
    cats = [_idname(c) for c in categories]

    def role(name):
        v = (form.get(name) or "").strip()
        return v if v in role_ids else ""

    def chan(name):
        v = (form.get(name) or "").strip()
        return v if v in chan_ids else ""

    def category(prefix):
        """A category is picked by name; an existing one is matched, a missing one is created by the bot."""
        name = (form.get(f"{prefix}_name") or "").strip()[:100]
        match = next((i for i, n in cats if n.strip().lower() == name.lower()), "") if name else ""
        return name, match

    receiver = (form.get("receiver_ign") or "").strip()
    if receiver and not _IGN_RE.fullmatch(receiver):
        return None, None, "receiver_ign"
    ppb = parse_amount(form.get("price_per_block"))
    if ppb is None:
        return None, None, "ppb"
    fee = _percent(form.get("fee_percent"), PAYOUT_FEE_PERCENT)
    if fee is None:
        return None, None, "fee"
    lim_txt = (form.get("max_tickets_per_user") or "").strip()
    try:
        max_tickets = 2 if lim_txt == "" else int(lim_txt)
    except ValueError:
        return None, None, "ticket_limit"
    if not 1 <= max_tickets <= 50:
        return None, None, "ticket_limit"
    color = (form.get("panel_color") or "").strip()
    if color and not _COLOR_RE.fullmatch(color):
        return None, None, "color"
    if color:
        color = "#" + _COLOR_RE.fullmatch(color).group(1).lower()

    # the owners are paid out of the server fee: 0 (off) or 1..fee, and owner1 + owner2 <= fee
    owner_ign = (form.get("owner_ign") or "").strip()
    if owner_ign and not _IGN_RE.fullmatch(owner_ign):
        return None, None, "owner_ign"
    owner_fee = _percent(form.get("owner_fee_percent"), 0)
    if owner_fee is None or (owner_fee and not 1 <= owner_fee <= fee):
        return None, None, "owner_fee"
    if owner_fee and not owner_ign:
        return None, None, "owner_ign_missing"
    owner2_ign = (form.get("owner2_ign") or "").strip()
    if owner2_ign and not _IGN_RE.fullmatch(owner2_ign):
        return None, None, "owner2_ign"
    owner2_fee = _percent(form.get("owner2_fee_percent"), 0)
    if owner2_fee is None or (owner2_fee and not 1 <= owner2_fee <= fee - owner_fee):
        return None, None, "owner2_fee"
    if owner2_fee and not owner2_ign:
        return None, None, "owner2_ign_missing"
    if owner2_fee and owner2_ign.lower().lstrip(".") == owner_ign.lower().lstrip("."):
        return None, None, "owner2_same"

    cat_name, cat_id = category("category")
    fin_name, fin_id = category("finished_category")
    update = {
        "ping_role_id": role("ping_role_id"),
        "allow_role_ids": [v for v in form.getlist("allow_role_ids") if v in role_ids],
        "manager_role_id": role("manager_role_id"),
        "customer_role_id": role("customer_role_id"),
        "category_id": cat_id, "category_name": cat_name,
        "finished_category_id": fin_id, "finished_category_name": fin_name,
        "receiver_ign": receiver,
        "payment_log_channel_id": chan("payment_log_channel_id"),
        "builder_payout_log_channel_id": chan("builder_payout_log_channel_id"),
        "build_transcript_channel_id": chan("build_transcript_channel_id"),
        "review_channel_id": chan("review_channel_id"),
        "price_per_block": ppb, "fee_percent": fee, "max_tickets_per_user": max_tickets,
        "owner_ign": owner_ign, "owner_fee_percent": owner_fee,
        "owner2_ign": owner2_ign if owner2_fee else "", "owner2_fee_percent": owner2_fee,
        "panel_title": (form.get("panel_title") or "").strip()[:200],
        "panel_intro": (form.get("panel_intro") or "").strip()[:1000],
        "panel_color": color,
    }
    return update, list(LEGACY_KEYS), None


ERROR_TEXT = {
    "receiver_ign": "The receiver IGN isn't a valid Minecraft name.",
    "ppb": "Price per block must be a number like 250, 2.5k or 1m (0 turns digouts off).",
    "fee": "The server fee must be a whole number from 0 to 100.",
    "ticket_limit": "Max open tickets per person must be a whole number from 1 to 50.",
    "color": "The panel colour must look like #5865F2.",
    "owner_ign": "The owner IGN isn't a valid Minecraft name.",
    "owner_fee": "The owner's cut must be a whole number from 1 up to the server fee (or empty for none).",
    "owner_ign_missing": "Enter the owner's IGN before giving them a cut.",
    "owner2_ign": "The 2nd owner IGN isn't a valid Minecraft name.",
    "owner2_fee": "The 2nd owner's cut must be from 1 up to what is left of the server fee after the 1st owner.",
    "owner2_ign_missing": "Enter the 2nd owner's IGN before giving them a cut.",
    "owner2_same": "The 2nd owner must be a different player.",
    "panel_image_size": "That panel picture is too big (banner 5 MB, logo 2 MB).",
    "panel_image_type": "Panel pictures must be PNG, JPG, GIF or WebP.",
    "name": "Give the build a name.", "price": "Enter a price like 250k, 1.5m or 2b.",
    "filetype": "Build files must be .litematic, .schem or .nbt.", "nofile": "Choose the build file to upload.",
    "notfound": "That build no longer exists.", "upload_too_big": "That file is over the 25 MB upload limit.",
    "ledger_user": "Enter the builder's Discord user ID (digits only).",
    "ledger_form": "Check the entry: a name, worth and received amounts (like 250k), and a rating from 1 to 5 or empty.",
    "ledger_missing": "That entry no longer exists.",
    "reset_confirm": "Type RESET to confirm wiping the stats.",
}
