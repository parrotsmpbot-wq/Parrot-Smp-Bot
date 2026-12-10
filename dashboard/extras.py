"""Dashboard routes for the new features ported from Donut Network Railway:
AI chat toggle + AI key management, the market settings, the public
landing page, the public-status endpoint, and the health badge page.

This registers a single blueprint `extras_bp` that the dashboard app mounts.
Adding to /admin: the AI Keys tab and the Health tab are added to the admin
page's tabs via the templates; per-guild pages are added to the sidebar in
`_sidebar.html`.

Routes follow the existing dashboard pattern in dashboard/routes.py: every
per-guild page goes through `_require_guild_access` and every /admin page
through `admin_logged_in`.

NOTE: the bot has no plan tiers — it's completely free. The Plans page and
utils/plans.py were removed; the public landing page at /landing now shows a
single "$0 forever" card.
"""
import secrets
from flask import (Blueprint, render_template, request, redirect, url_for,
                   session, jsonify, abort)

from dashboard import db as dashboard_db
from dashboard import admin, botguilds
from dashboard.admin import admin_logged_in
from dashboard.auth import user_can_manage_guild
from dashboard.routes import _is_authed, _require_guild_access
from utils import llm, health
from utils.log import get_logger

logger = get_logger(__name__)

extras_bp = Blueprint("extras", __name__)


# ---------------------------------------------------------------------------
# /admin -> AI Keys
# ---------------------------------------------------------------------------
@extras_bp.route("/admin/ai-keys")
def admin_ai_keys_page():
    if not admin_logged_in():
        return redirect(url_for("admin.admin_login", next=request.path))
    keys = llm.list_keys_admin()
    owner_bypass_doc = dashboard_db.get_db().bot_settings.find_one({"_id": "ai_owner_bypass"}) or {}
    owner_bypass = bool(owner_bypass_doc.get("enabled", False))
    return render_template(
        "admin_ai_keys.html",
        active_admin_tab="ai_keys",
        keys=keys,
        providers=llm.KEY_PROVIDERS,
        owner_bypass=owner_bypass,
    )


@extras_bp.route("/admin/ai-keys/add", methods=["POST"])
def admin_ai_keys_add():
    if not admin_logged_in():
        abort(403)
    provider = (request.form.get("provider") or "").strip().lower()
    key = (request.form.get("key") or "").strip()
    label = (request.form.get("label") or "").strip()
    tier = (request.form.get("tier") or "free").strip()
    err = llm.add_key(provider, key, label, tier)
    if err:
        return redirect(url_for("extras.admin_ai_keys_page", error=err))
    return redirect(url_for("extras.admin_ai_keys_page", ok="added"))


@extras_bp.route("/admin/ai-keys/<key_id>/toggle", methods=["POST"])
def admin_ai_keys_toggle(key_id):
    if not admin_logged_in():
        abort(403)
    enabled = request.form.get("enabled") == "1"
    llm.set_key_enabled(key_id, enabled)
    return redirect(url_for("extras.admin_ai_keys_page"))


@extras_bp.route("/admin/ai-keys/<key_id>/remove", methods=["POST"])
def admin_ai_keys_remove(key_id):
    if not admin_logged_in():
        abort(403)
    llm.remove_key(key_id)
    return redirect(url_for("extras.admin_ai_keys_page", ok="removed"))


@extras_bp.route("/admin/ai-keys/<key_id>/test", methods=["POST"])
def admin_ai_keys_test(key_id):
    if not admin_logged_in():
        abort(403)
    ok, detail = llm.test_key(key_id)
    return jsonify({"ok": ok, "detail": detail})


@extras_bp.route("/admin/ai-keys/owner-bypass", methods=["POST"])
def admin_ai_keys_owner_bypass():
    if not admin_logged_in():
        abort(403)
    on = request.form.get("enabled") == "1"
    dashboard_db.get_db().bot_settings.update_one(
        {"_id": "ai_owner_bypass"},
        {"$set": {"enabled": bool(on)}},
        upsert=True,
    )
    return redirect(url_for("extras.admin_ai_keys_page", ok="bypass"))


# ---------------------------------------------------------------------------
# /admin -> Health
# ---------------------------------------------------------------------------
@extras_bp.route("/admin/health")
def admin_health_page():
    if not admin_logged_in():
        return redirect(url_for("admin.admin_login", next=request.path))
    db = dashboard_db.get_db()
    h = health.get_health(db)
    try:
        dbh = health.get_database_health(db)
    except Exception as e:  # noqa: BLE001
        dbh = {"overall": "red", "checks": [{"name": "Database", "status": "red", "detail": str(e)[:200]}],
               "collections": [], "info": {}, "checked_at": ""}
    return render_template("admin_health.html", active_admin_tab="health", health=h, dbh=dbh)


@extras_bp.route("/api/public-status")
def public_status():
    """Public status endpoint (cached 30s by the caller). Returns {ok, status}."""
    db = dashboard_db.get_db()
    return jsonify(health.public_status(db))


# ---------------------------------------------------------------------------
# Public landing page (no auth) — /landing
# ---------------------------------------------------------------------------
@extras_bp.route("/landing")
def public_landing():
    site = dashboard_db.get_site_settings()
    return render_template("landing.html", site=site)


# ---------------------------------------------------------------------------
# Per-guild: AI Chat settings
# ---------------------------------------------------------------------------
@extras_bp.route("/guild/<guild_id>/ai-chat")
def ai_chat_page(guild_id):
    discord_session = _discord_session()
    if not _is_authed(discord_session):
        return redirect(url_for("dashboard.login"))
    guild = _require_guild_access(discord_session, guild_id)
    settings = dashboard_db.get_guild_settings(guild_id) or {}
    ai = settings.get("ai_chat") or {}
    return render_template(
        "ai_chat.html",
        guild_id=guild_id, guild=guild,
        active_nav="ai_chat",
        enabled=bool(ai.get("enabled", False)),
        search_enabled=bool(ai.get("search_enabled", False)),
        configured=llm.is_configured(),
        search_configured=llm.search_configured(),
    )


@extras_bp.route("/guild/<guild_id>/ai-chat/save", methods=["POST"])
def ai_chat_save(guild_id):
    discord_session = _discord_session()
    if not _is_authed(discord_session):
        abort(403)
    _require_guild_access(discord_session, guild_id)
    enabled = request.form.get("enabled") == "1"
    search_enabled = request.form.get("search_enabled") == "1"
    dashboard_db.update_guild_settings(guild_id, {
        "ai_chat": {"enabled": enabled, "search_enabled": search_enabled}
    })
    return redirect(url_for("extras.ai_chat_page", guild_id=guild_id, ok="saved"))


# ---------------------------------------------------------------------------
# Per-guild: Market settings
# ---------------------------------------------------------------------------
@extras_bp.route("/guild/<guild_id>/market")
def market_page(guild_id):
    from cogs import market as m
    discord_session = _discord_session()
    if not _is_authed(discord_session):
        return redirect(url_for("dashboard.login"))
    guild = _require_guild_access(discord_session, guild_id)
    # We can't await from Flask, but the cog's get_market_settings is async — use sync DB.
    doc = dashboard_db.get_db()["market_settings"].find_one({"_id": str(guild_id)}) or {}
    for k, v in m._defaults().items():
        doc.setdefault(k, v)
    return render_template(
        "market.html",
        guild_id=guild_id, guild=guild,
        active_nav="market",
        s=doc,
        channels=_text_channels(guild),
        roles=_guild_roles(guild),
    )


@extras_bp.route("/guild/<guild_id>/market/save", methods=["POST"])
def market_save(guild_id):
    discord_session = _discord_session()
    if not _is_authed(discord_session):
        abort(403)
    _require_guild_access(discord_session, guild_id)

    def _id(field):
        v = (request.form.get(field) or "").strip()
        return v if v.isdigit() else None

    def _ids(field):
        raw = (request.form.get(field) or "").replace("\n", ",").split(",")
        return [x.strip() for x in raw if x.strip().isdigit()]

    def _num(field, default, coerce=int):
        v = (request.form.get(field) or "").strip()
        try:
            return coerce(v) if v else default
        except (ValueError, TypeError):
            return default

    update = {
        "enabled": request.form.get("enabled") == "1",
        "listing_channel_id": _id("listing_channel_id"),
        "deal_category_id": _id("deal_category_id"),
        "deal_log_channel_id": _id("deal_log_channel_id"),
        "middleman_role_id": _id("middleman_role_id"),
        "force_role_ids": _ids("force_role_ids"),
        "listing_cap": _num("listing_cap", 50),
        "expiry_hours": _num("expiry_hours", 72),
        "approval_required": request.form.get("approval_required") == "1",
        "min_price": _num("min_price", 0),
        "max_price": _num("max_price", 10_000_000_000),
        "cooldown_seconds": _num("cooldown_seconds", 60),
        "vouches_needed_to_sell": _num("vouches_needed_to_sell", 0),
        "deal_timeout_minutes": _num("deal_timeout_minutes", 60),
        "fee_pct": _num("fee_pct", 5, coerce=float),
        "pay_tax_pct": _num("pay_tax_pct", 0, coerce=float),
    }
    dashboard_db.get_db()["market_settings"].update_one(
        {"_id": str(guild_id)}, {"$set": update}, upsert=True
    )
    return redirect(url_for("extras.market_page", guild_id=guild_id, ok="saved"))


# ---------------------------------------------------------------------------
# Per-guild: Schematics (ported from Donut Network Railway)
# Staff forward a schematic into a forward channel; the bot (cogs/schematics.py) renames it and posts it in
# the paired post channel. Collections: schematic_settings (pairs + points), schematics (numbered records),
# schematic_counters, schematic_jobs (queue the bot polls every 5s: add / edit / delete / reset_points) and
# schematic_files (GridFS, uploads of the "Add a schematic by hand" form).
# ---------------------------------------------------------------------------
_SCHEM_EXTS = (".litematic", ".schem", ".nbt")
_SCHEM_MAX_BYTES = 25 * 1024 * 1024
_SCHEM_PHOTO_MAX = 8 * 1024 * 1024
_SCHEM_MAX_PAIRS = 25


def _sniff_image(data: bytes):
    """(extension, mimetype) from the file's real bytes, or None if it isn't png / jpg / gif / webp."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png", "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg", "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif", "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    return None


def _schem_int(text, lo=1, hi=999_999_999):
    try:
        n = int(str(text).strip())
    except (TypeError, ValueError):
        return None
    return n if lo <= n <= hi else None


@extras_bp.route("/guild/<guild_id>/schematics", methods=["GET", "POST"])
def schematics_page(guild_id):
    import re
    import uuid
    from datetime import datetime, timezone
    from utils import schematic_points as sp

    discord_session = _discord_session()
    if not _is_authed(discord_session):
        if request.method == "POST":
            abort(403)
        return redirect(url_for("dashboard.login"))
    guild = _require_guild_access(discord_session, guild_id)
    guild_id = str(guild_id)
    db = dashboard_db.get_db()
    base = url_for("extras.schematics_page", guild_id=guild_id)
    channels = _text_channels(guild)
    roles = _guild_roles(guild)
    text_ids = {c["id"] for c in channels}
    role_ids = {r["id"] for r in roles}
    settings_col, records_col = db["schematic_settings"], db["schematics"]

    def pairs_now():
        return list((settings_col.find_one({"_id": guild_id}) or {}).get("pairs") or [])

    def queue(op, **kw):
        db["schematic_jobs"].insert_one({"guild_id": guild_id, "op": op, "status": "queued",
                                         "created_at": datetime.now(timezone.utc), **kw})

    if request.method == "POST":
        act = request.form.get("action", "")

        if act in ("save_pair", "delete_pair"):
            pairs = pairs_now()
            pid = request.form.get("pair_id", "")
            if act == "delete_pair":
                settings_col.update_one({"_id": guild_id}, {"$set": {"pairs": [p for p in pairs if p.get("id") != pid]}}, upsert=True)
                return redirect(f"{base}?saved=pair_deleted")
            fwd, post = request.form.get("forward_channel_id", ""), request.form.get("post_channel_id", "")
            if fwd not in text_ids or post not in text_ids:
                return redirect(f"{base}?error=channels")
            if fwd == post:
                return redirect(f"{base}?error=same")
            if any(p.get("forward_channel_id") == fwd and p.get("id") != pid for p in pairs):
                return redirect(f"{base}?error=dupforward")
            raw_pts = request.form.get("points", "").strip()
            pair_points = sp.clamp_points(raw_pts, None) if raw_pts else None
            if raw_pts and pair_points is None:
                return redirect(f"{base}?error=points")
            entry = {
                "points": pair_points,                       # None = use the default below
                "header_position": "below" if request.form.get("header_position") == "below" else "above",
                "show_sn": request.form.get("show_sn") == "1",
                "poster_format": request.form.get("poster_format", "").strip()[:200],   # "" = no poster line
                "forward_channel_id": fwd, "post_channel_id": post,
                "header": request.form.get("header", "").strip()[:300],
                "title_format": request.form.get("title_format", "").strip()[:200],
                "creator_format": request.form.get("creator_format", "").strip()[:200],
                "description": request.form.get("description", "").strip()[:1000],
                "filename_format": request.form.get("filename_format", "").strip()[:100],
            }
            existing = next((p for p in pairs if p.get("id") == pid), None)
            if existing:
                existing.update(entry)
            else:
                if len(pairs) >= _SCHEM_MAX_PAIRS:
                    return redirect(f"{base}?error=toomany")
                pairs.append({"id": uuid.uuid4().hex[:10], **entry})
            settings_col.update_one({"_id": guild_id}, {"$set": {"pairs": pairs}}, upsert=True)
            return redirect(f"{base}?saved=pair")

        if act == "save_points":
            default_pts = sp.clamp_points(request.form.get("points_default", ""), None)
            if default_pts is None:
                return redirect(f"{base}?error=points")
            role_pick = request.form.get("role_id", "")
            if role_pick and role_pick not in role_ids:
                return redirect(f"{base}?error=role")
            settings_col.update_one({"_id": guild_id}, {"$set": {
                "points_default": default_pts, "role_id": role_pick,
                "unknown_creator": request.form.get("unknown_creator") == "1"}}, upsert=True)
            return redirect(f"{base}?saved=points")

        if act == "reset_points":
            if request.form.get("confirm") != "yes":
                return redirect(base)
            queue("reset_points", label="reset all points")
            return redirect(f"{base}?saved=queued")

        if act == "set_counter":
            n = _schem_int(request.form.get("last"), 0)
            if n is None:
                return redirect(f"{base}?error=number")
            db["schematic_counters"].update_one({"_id": guild_id}, {"$set": {"last": n}}, upsert=True)
            return redirect(f"{base}?saved=counter")

        if act == "add":
            pair = next((p for p in pairs_now() if p.get("id") == request.form.get("pair_id")), None)
            title = request.form.get("title", "").strip()[:100]
            creator = request.form.get("creator", "").strip()[:64]
            if pair is None or not title or not creator:
                return redirect(f"{base}?error=addfields")
            raw_no = request.form.get("number", "").strip()
            number = _schem_int(raw_no) if raw_no else None
            if raw_no and number is None:
                return redirect(f"{base}?error=number")
            if number is not None and records_col.find_one({"guild_id": guild_id, "number": number}, {"_id": 1}):
                return redirect(f"{base}?error=numbertaken")
            f = request.files.get("schematic")
            if not f or not f.filename or not f.filename.lower().endswith(_SCHEM_EXTS):
                return redirect(f"{base}?error=filetype")
            data = f.read(_SCHEM_MAX_BYTES + 1)
            if not data or len(data) > _SCHEM_MAX_BYTES:
                return redirect(f"{base}?error=filesize")
            photos = [x for x in request.files.getlist("photos") if x and x.filename]
            if len(photos) > 9:
                return redirect(f"{base}?error=photos")
            photo_blobs = []
            for x in photos:
                blob = x.read(_SCHEM_PHOTO_MAX + 1)
                kind = _sniff_image(blob) if blob else None
                if not kind or len(blob) > _SCHEM_PHOTO_MAX:
                    return redirect(f"{base}?error=photo")
                photo_blobs.append((f"photo{len(photo_blobs) + 1}.{kind[0]}", blob))
            import gridfs
            fs = gridfs.GridFS(db, collection="schematic_files")
            ext = next(e for e in _SCHEM_EXTS if f.filename.lower().endswith(e))
            schem_id = fs.put(data, filename="schematic" + ext)
            photo_ids = [fs.put(b, filename=n) for n, b in photo_blobs]
            queue("add", pair_id=pair["id"], title=title, creator=creator, number=number,
                  schem_file_id=schem_id, schem_name="schematic" + ext, photo_file_ids=photo_ids,
                  photo_names=[n for n, _ in photo_blobs], label=title)
            return redirect(f"{base}?saved=queued")

        if act in ("edit", "delete"):
            number = _schem_int(request.form.get("number"))
            rec = records_col.find_one({"guild_id": guild_id, "number": number}) if number else None
            if not rec:
                return redirect(f"{base}?error=notfound")
            if act == "delete":
                queue("delete", number=number, label=rec.get("title", ""))
                return redirect(f"{base}?saved=queued")
            title = request.form.get("title", "").strip()[:100]
            creator = request.form.get("creator", "").strip()[:64]
            new_no = _schem_int(request.form.get("new_number") or number)
            if not title or not creator or new_no is None:
                return redirect(f"{base}?error=addfields")
            if new_no != number and records_col.find_one({"guild_id": guild_id, "number": new_no}, {"_id": 1}):
                return redirect(f"{base}?error=numbertaken")
            queue("edit", number=number, label=title,
                  fields={"title": title, "creator": creator, "number": new_no,
                          "description": request.form.get("description", "").strip()[:1000]})
            return redirect(f"{base}?saved=queued")
        return redirect(base)

    q = request.args.get("q", "").strip()
    flt = {"guild_id": guild_id, "status": "posted"}
    if q:
        n = _schem_int(q)
        flt["$or"] = ([{"number": n}] if n else []) + [{"title": {"$regex": re.escape(q), "$options": "i"}},
                                                        {"creator": {"$regex": re.escape(q), "$options": "i"}}]
    total = records_col.count_documents({"guild_id": guild_id, "status": "posted"})
    rows = list(records_col.find(flt).sort("number", -1).limit(300))
    chan_name = {c["id"]: c["name"] for c in channels}
    for r in rows:
        ca = r.get("created_at")
        r["date"] = ca.strftime("%Y-%m-%d") if hasattr(ca, "strftime") else "—"
        mid = r.get("post_message_id") or r.get("message_id")
        r["url"] = f"https://discord.com/channels/{guild_id}/{r.get('post_channel_id')}/{mid}"
        r["channel"] = chan_name.get(str(r.get("post_channel_id")), "deleted channel")
    jobs = list(db["schematic_jobs"].find({"guild_id": guild_id}).sort("created_at", -1).limit(10))
    for j in jobs:
        ca = j.get("created_at")
        j["when"] = ca.strftime("%Y-%m-%d %H:%M") if hasattr(ca, "strftime") else "—"
    counter = (db["schematic_counters"].find_one({"_id": guild_id}) or {}).get("last", 0)
    settings_doc = settings_col.find_one({"_id": guild_id}) or {}
    top = []
    for uid, pts, cnt in sp.top_points(db, guild_id, sp.LEADERBOARD_SIZE):
        last = records_col.find_one({"guild_id": guild_id, "awarded_to": uid}, {"awarded_name": 1},
                                    sort=[("created_at", -1)]) or {}
        top.append({"uid": uid, "name": last.get("awarded_name") or uid, "points": pts, "count": cnt})
    return render_template(
        "schematics.html", guild_id=guild_id, guild=guild, active_nav="schematics",
        channels=channels, roles=roles, settings=settings_doc, default_points=sp.default_points(settings_doc),
        top=top, pairs=pairs_now(), chan_name=chan_name, rows=rows, total=total, q=q, jobs=jobs, counter=counter,
        saved=request.args.get("saved"), error=request.args.get("error"),
    )


# ---------------------------------------------------------------------------
# Helpers (mirror dashboard.routes)
# ---------------------------------------------------------------------------
def _discord_session():
    from dashboard.app import discord_session
    return discord_session


def _text_channels(guild):
    out = []
    if guild is None:
        return out
    try:
        for ch in guild.text_channels:
            out.append({"id": str(ch.id), "name": ch.name})
    except Exception:
        pass
    return out


def _guild_roles(guild):
    out = []
    if guild is None:
        return out
    try:
        for r in guild.roles:
            if r.name != "@everyone":
                out.append({"id": str(r.id), "name": r.name})
    except Exception:
        pass
    return out
