"""
Health badge: probes MongoDB, the bot service, log saving, and the dashboard
itself, and returns a single green / amber / red summary plus a list of
per-component statuses. Surfaced on /admin -> Health (sidebar) and as a
small badge on every /admin page (top-right).
"""
import contextlib
import os
import time
from datetime import datetime, timezone, timedelta

import pymongo

from config import settings
from utils.log import get_logger

logger = get_logger(__name__)

PROBE_TIMEOUT_MS = 1500
BOT_HEARTBEAT_STALE_SECONDS = 120


def _timeout(seconds: float):
    """Cap a PyMongo call (pymongo 4.2+). Without it a dead database would hang the
    page for ~30s while the driver looks for a server."""
    t = getattr(pymongo, "timeout", None)
    return t(seconds) if t else contextlib.nullcontext()


def _probe_mongo(db) -> dict:
    """Sync PyMongo ping. (This used the async client without awaiting it, so it always
    said green even when the database was down.)"""
    try:
        t = time.perf_counter()
        with _timeout(3):
            db.client.admin.command("ping")
        ms = (time.perf_counter() - t) * 1000
        return {"name": "MongoDB", "status": "green", "detail": f"ping ok ({ms:.0f} ms)"}
    except Exception as e:  # noqa: BLE001
        return {"name": "MongoDB", "status": "red", "detail": f"{type(e).__name__}: {str(e)[:120]}"}


def _probe_bot_heartbeat(db) -> dict:
    """The bot writes a heartbeat to bot_settings {_id: 'heartbeat'} every 15s."""
    try:
        doc = db["bot_settings"].find_one({"_id": "heartbeat"}) or {}
        ts = doc.get("ts") or 0
        if ts == 0:
            return {"name": "Bot service", "status": "amber", "detail": "No heartbeat yet"}
        age = time.time() - float(ts)
        if age > BOT_HEARTBEAT_STALE_SECONDS:
            return {"name": "Bot service", "status": "red",
                    "detail": f"Heartbeat is {int(age)}s old"}
        return {"name": "Bot service", "status": "green", "detail": f"heartbeat {int(age)}s ago"}
    except Exception as e:  # noqa: BLE001
        return {"name": "Bot service", "status": "amber", "detail": str(e)[:120]}


def _probe_log_save(db) -> dict:
    """A recent error in bot_errors means the logger is writing."""
    try:
        latest = db["bot_errors"].find_one(sort=[("ts", -1)])
        if not latest:
            return {"name": "Log saving", "status": "green", "detail": "no errors recorded"}
        age = time.time() - float(latest.get("ts") or 0)
        return {"name": "Log saving", "status": "green",
                "detail": f"last error {int(age)}s ago"}
    except Exception as e:  # noqa: BLE001
        return {"name": "Log saving", "status": "amber", "detail": str(e)[:120]}


def _probe_dashboard() -> dict:
    """This is the dashboard replying, so it's always green here."""
    return {"name": "Dashboard", "status": "green", "detail": "responding"}


def get_health(db) -> dict:
    """Run every probe. Returns {overall: 'green'|'amber'|'red', components: [...]}."""
    components = [
        _probe_mongo(db),
        _probe_bot_heartbeat(db),
        _probe_log_save(db),
        _probe_dashboard(),
    ]
    statuses = [c["status"] for c in components]
    if "red" in statuses:
        overall = "red"
    elif "amber" in statuses:
        overall = "amber"
    else:
        overall = "green"
    return {"overall": overall, "components": components, "checked_at": datetime.now(timezone.utc).isoformat()}


def public_status(db) -> dict:
    """A short {ok: bool, status: 'green'|'amber'|'red'} for the public-status endpoint."""
    try:
        return {"ok": True, "status": get_health(db)["overall"]}
    except Exception:
        return {"ok": False, "status": "red"}


# ---------------------------------------------------------------------------
# Database health (the detailed section on /admin -> Health)
# ---------------------------------------------------------------------------
# Atlas' free (M0) cluster holds 512 MB. Set DB_SIZE_LIMIT_MB if your plan is bigger.
def _limit_mb() -> float:
    try:
        return float(os.getenv("DB_SIZE_LIMIT_MB", "512"))
    except ValueError:
        return 512.0


def _human(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def _worst(statuses) -> str:
    return "red" if "red" in statuses else "amber" if "amber" in statuses else "green"


def get_database_health(db) -> dict:
    """Latency, a real write+read test, storage use, server info and a per-collection
    size table. Every part is wrapped: one failing check never hides the others."""
    checks, collections, info = [], [], {}

    # 1) ping latency
    try:
        t = time.perf_counter()
        with _timeout(5):
            db.client.admin.command("ping")
        ms = (time.perf_counter() - t) * 1000
        st = "green" if ms < 300 else "amber" if ms < 1000 else "red"
        checks.append({"name": "Ping", "status": st, "detail": f"{ms:.0f} ms"})
    except Exception as e:  # noqa: BLE001
        checks.append({"name": "Ping", "status": "red", "detail": f"{type(e).__name__}: {str(e)[:120]}"})
        return {"overall": "red", "checks": checks, "collections": [], "info": {},
                "checked_at": datetime.now(timezone.utc).isoformat()}

    # 2) write + read + delete round trip
    try:
        col = db["_health_check"]
        t = time.perf_counter()
        with _timeout(5):
            col.replace_one({"_id": "probe"}, {"_id": "probe", "ts": time.time()}, upsert=True)
            got = col.find_one({"_id": "probe"})
            col.delete_one({"_id": "probe"})
        ms = (time.perf_counter() - t) * 1000
        if not got:
            checks.append({"name": "Write / read test", "status": "red", "detail": "wrote a document but could not read it back"})
        else:
            st = "green" if ms < 600 else "amber" if ms < 2000 else "red"
            checks.append({"name": "Write / read test", "status": st, "detail": f"write, read and delete took {ms:.0f} ms"})
    except Exception as e:  # noqa: BLE001
        checks.append({"name": "Write / read test", "status": "red",
                       "detail": f"can't write: {type(e).__name__}: {str(e)[:120]}"})

    # 3) storage use
    try:
        with _timeout(10):
            ds = db.command("dbstats")
        storage = ds.get("storageSize", 0) + ds.get("indexSize", 0)
        limit = _limit_mb() * 1024 * 1024
        pct = storage / limit * 100 if limit else 0
        st = "green" if pct < 70 else "amber" if pct < 90 else "red"
        checks.append({"name": "Storage", "status": st,
                       "detail": f"{_human(storage)} of {_limit_mb():.0f} MB used ({pct:.0f}%)"})
        info.update({
            "Database": db.name,
            "Collections": ds.get("collections", 0),
            "Documents": f"{ds.get('objects', 0):,}",
            "Data size": _human(ds.get("dataSize", 0)),
            "Storage size": _human(ds.get("storageSize", 0)),
            "Index size": _human(ds.get("indexSize", 0)),
            "Storage used": f"{pct:.0f}% of {_limit_mb():.0f} MB",
        })
    except Exception as e:  # noqa: BLE001
        checks.append({"name": "Storage", "status": "amber", "detail": f"couldn't read stats: {str(e)[:120]}"})

    # 4) server info (some hosted plans block parts of this; that's fine)
    try:
        with _timeout(5):
            info["Server version"] = db.client.server_info().get("version", "?")
    except Exception:  # noqa: BLE001
        pass
    try:
        with _timeout(5):
            ss = db.client.admin.command("serverStatus")
        conns = ss.get("connections") or {}
        if conns:
            info["Connections"] = f"{conns.get('current', '?')} open, {conns.get('available', '?')} available"
        if ss.get("uptime"):
            d, r = divmod(int(ss["uptime"]), 86400)
            info["Server uptime"] = f"{d}d {r // 3600}h"
    except Exception:  # noqa: BLE001
        pass

    # 5) per-collection sizes, biggest first
    try:
        with _timeout(20):
            names = sorted(n for n in db.list_collection_names() if not n.startswith("system."))
        for name in names[:120]:
            try:
                with _timeout(5):
                    cs = db.command("collstats", name)
                collections.append({
                    "name": name, "count": cs.get("count", 0),
                    "size": cs.get("size", 0), "storage": cs.get("storageSize", 0),
                    "indexes": cs.get("nindexes", 0), "index_size": cs.get("totalIndexSize", 0),
                })
            except Exception:  # noqa: BLE001
                try:
                    collections.append({"name": name, "count": db[name].estimated_document_count(),
                                        "size": 0, "storage": 0, "indexes": 0, "index_size": 0})
                except Exception:  # noqa: BLE001
                    pass
        collections.sort(key=lambda c: c["storage"] + c["index_size"], reverse=True)
        for c in collections:
            c["size_h"], c["storage_h"], c["index_size_h"] = _human(c["size"]), _human(c["storage"]), _human(c["index_size"])
            c["count_h"] = f"{c['count']:,}"
        if len(names) > 120:
            checks.append({"name": "Collections", "status": "amber",
                           "detail": f"{len(names)} collections; the table lists the first 120"})
    except Exception as e:  # noqa: BLE001
        checks.append({"name": "Collections", "status": "amber", "detail": f"couldn't list: {str(e)[:120]}"})

    return {"overall": _worst([c["status"] for c in checks]), "checks": checks,
            "collections": collections, "info": info,
            "checked_at": datetime.now(timezone.utc).isoformat()}
