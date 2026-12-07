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
# Per-guild: Schematics posting
# ---------------------------------------------------------------------------
@extras_bp.route("/guild/<guild_id>/schematics")
def schematics_page(guild_id):
    from cogs import schematics as sch
    discord_session = _discord_session()
    if not _is_authed(discord_session):
        return redirect(url_for("dashboard.login"))
    guild = _require_guild_access(discord_session, guild_id)
    doc = dashboard_db.get_db()["schematic_settings"].find_one({"_id": str(guild_id)}) or {}
    for k, v in sch._defaults().items():
        doc.setdefault(k, v)
    posts = list(dashboard_db.get_db()["schematic_posts"].find(
        {"guild_id": str(guild_id)},
        projection={"_id": 0, "post_id": 1, "title": 1, "filename": 1,
                    "channel_id": 1, "message_id": 1, "posted_by": 1, "posted_at": 1, "size_xyz": 1},
    ).sort("posted_at", -1).limit(50))
    return render_template(
        "schematics.html",
        guild_id=guild_id, guild=guild,
        active_nav="schematics",
        s=doc,
        channels=_text_channels(guild),
        roles=_guild_roles(guild),
        posts=posts,
    )


@extras_bp.route("/guild/<guild_id>/schematics/save", methods=["POST"])
def schematics_save(guild_id):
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

    update = {
        "channel_id": _id("channel_id"),
        "allow_role_ids": _ids("allow_role_ids"),
        "default_title": (request.form.get("default_title") or "").strip()[:200],
    }
    dashboard_db.get_db()["schematic_settings"].update_one(
        {"_id": str(guild_id)}, {"$set": update}, upsert=True
    )
    return redirect(url_for("extras.schematics_page", guild_id=guild_id, ok="saved"))


@extras_bp.route("/guild/<guild_id>/schematics/post", methods=["POST"])
def schematics_post(guild_id):
    """Upload a file from the dashboard -> queue a dashboard task the bot picks up."""
    discord_session = _discord_session()
    if not _is_authed(discord_session):
        abort(403)
    _require_guild_access(discord_session, guild_id)

    f = request.files.get("file")
    if f is None or not f.filename:
        return redirect(url_for("extras.schematics_page", guild_id=guild_id, error="nofile"))
    data = f.read()
    if len(data) > 25 * 1024 * 1024:
        return redirect(url_for("extras.schematics_page", guild_id=guild_id, error="toobig"))
    title = (request.form.get("title") or "").strip()[:200]
    description = (request.form.get("description") or "").strip()[:1000]
    channel_id = (request.form.get("channel_id") or "").strip()

    # Save to GridFS-ish: store as a dashboard task with the bytes inline (capped at 25MB)
    from datetime import datetime, timezone
    dashboard_db.get_db().dashboard_tasks.insert_one({
        "type": "schematic_post",
        "guild_id": str(guild_id),
        "payload": {
            "guild_id": str(guild_id),
            "channel_id": channel_id,
            "filename": f.filename,
            "title": title,
            "description": description,
            "posted_by": "dashboard",
            "data_b64": __import__("base64").b64encode(data).decode("ascii"),
        },
        "created_at": datetime.now(timezone.utc),
        "done": False, "error": None,
    })
    return redirect(url_for("extras.schematics_page", guild_id=guild_id, ok="queued"))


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
