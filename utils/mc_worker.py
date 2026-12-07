"""
Client for the EXISTING in-game worker (no new Minecraft bot of our own).

Pixel Bot does not log into Minecraft and does not need anyone else to: it talks to the same
worker service that already runs in the Donut Network deployment, over the same HTTP routes and
with the same response shapes:

    GET /follow-start/<session>?receiver=<ign>&seconds=<n>   -> {ok, chat, last_id, error_code, error}
    GET /follow-events/<session>?since=<id>                  -> {active, events: [...]}
    GET /follow-stop/<session>?receiver=<ign>                -> {ok}
    GET /sessions/<discord_id>                              -> legacy single-account listing
    GET /accounts                                           -> multi-account listing (Bedrock mode)
    GET /health                                             -> {ok}

An event looks like {id, payer, receiver, value, res, raw}, where `res` is the display step
(1 for whole numbers, 1e3/1e6/1e9 when the server abbreviates with K/M/B) and `value` the amount
the worker parsed out of the chat line.

Two environment variables connect it, and NOTHING is copied from Donut Network:

    MC_WORKER_URL         host of the worker, e.g. https://mc.example.com  (default http://127.0.0.1:3001)
    MC_WORKER_API_KEY     only if the worker is the multi-account (Bedrock) deployment
    MC_WORKER_DISCORD_ID  only for the legacy single-account worker: the Discord ID that owns it

There is no per-guild key and no per-guild credential: one worker serves the whole bot, exactly
as one worker serves Donut Network.
"""
import asyncio
import os

import aiohttp

from utils.log import get_logger
logger = get_logger(__name__)


def _clean_env(name: str) -> str:
    """Read an env var and undo the usual copy/paste damage: outer whitespace and quotes."""
    v = (os.getenv(name) or "").strip()
    while len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'`":
        v = v[1:-1].strip()
    return v


def _clean_url(value: str) -> str:
    """Accept 'host', 'https://host/' or 'https://host/mcapi' and return 'https://host'."""
    v = (value or "").strip().rstrip("/")
    if v.lower().endswith("/mcapi"):
        v = v[: -len("/mcapi")].rstrip("/")
    if v and not v.lower().startswith(("http://", "https://")):
        v = "https://" + v
    return v


MC_WORKER_URL = _clean_url(_clean_env("MC_WORKER_URL")) or "http://127.0.0.1:3001"
MC_WORKER_API_KEY = _clean_env("MC_WORKER_API_KEY")
MC_WORKER_DISCORD_ID = _clean_env("MC_WORKER_DISCORD_ID")


def configured() -> bool:
    """True when a worker is configured at all (URL is enough for the local worker)."""
    return bool(MC_WORKER_URL)


def multi_account() -> bool:
    """True when the worker is the multi-account deployment (needs the API key header)."""
    return bool(MC_WORKER_API_KEY)


def url(path: str) -> str:
    return f"{MC_WORKER_URL}{path}"


def headers() -> dict:
    if multi_account():
        return {"X-API-Key": MC_WORKER_API_KEY}
    return {}


ERROR_HINTS = {
    "unauthorized": "the worker rejected the API key (check MC_WORKER_API_KEY).",
    "forbidden": "the API key isn't allowed to use that account (check the worker's API keys).",
    "no_ready_account": "no worker account is online right now.",
    "not_ready": "the worker account is offline right now.",
    "not_configured": "the worker isn't configured.",
    "no_session": "the worker account isn't linked.",
    "busy": "the account is already following someone else for another payment.",
    "not_found": "no player with that name was found.",
    "bad_user": "that doesn't look like a valid Minecraft username.",
    "error": "the bot couldn't send `/follow`.",
}


async def fetch_json(session: aiohttp.ClientSession, path: str, **params):
    """GET a worker route (adds the API-key header when the worker needs one)."""
    target = url(path)
    async with session.get(target, params=params or None, headers=headers()) as resp:
        # content_type=None: a proxy/Cloudflare error page (HTML) must not raise
        # ContentTypeError and get reported as a vague "not ready".
        try:
            return await resp.json(content_type=None)
        except Exception:
            body = (await resp.text())[:200].replace("\n", " ")
            logger.error(f"Worker {target} -> HTTP {resp.status}, not JSON: {body!r}")
            code = {401: "unauthorized", 403: "forbidden"}.get(resp.status, "not_ready")
            return {"ok": False, "error_code": code, "error": f"HTTP {resp.status} from worker"}


async def sessions(db) -> list:
    """Worker accounts available for payment watching (session ids).

    Multi-account worker: the accounts the API key may use, filtered to the ones online.
    Local single-account worker: the sessions linked to MC_WORKER_DISCORD_ID."""
    if not configured():
        return []
    if multi_account():
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
                data = await fetch_json(http, "/accounts")
        except Exception as e:
            logger.warning(f"worker: couldn't list accounts: {e}")
            return []
        if not isinstance(data, dict) or not data.get("ok"):
            logger.warning(f"worker: accounts listing failed: {data}")
            return []
        return [str(a["session_id"]) for a in (data.get("accounts") or [])
                if a.get("ready") and a.get("session_id")]

    if not MC_WORKER_DISCORD_ID or db is None:
        return []
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
            data = await fetch_json(http, f"/sessions/{MC_WORKER_DISCORD_ID}")
    except Exception as e:
        logger.warning(f"worker: couldn't list sessions: {e}")
        return []
    rows = data.get("sessions") if isinstance(data, dict) else data
    out = []
    for row in rows or []:
        sid = row.get("session_id") if isinstance(row, dict) else row
        if sid:
            out.append(str(sid))
    return out


if MC_WORKER_URL or MC_WORKER_API_KEY:
    logger.info(f"Worker: url={MC_WORKER_URL} "
                f"key={'set (' + str(len(MC_WORKER_API_KEY)) + ' chars)' if MC_WORKER_API_KEY else '(none)'} "
                f"-> {'multi-account' if multi_account() else 'local single-account'}")
