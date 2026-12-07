"""
LLM client shared by the AI chat cog and the dashboard AI tools page.

Adapted from the Donut Network Railway implementation, scoped to Pixel Bot:
  - same multi-provider key pool (Groq, OpenRouter free, Tavily for search),
  - same round-robin + rate-limit + auth-cooldown handling,
  - keys live in the bot_settings collection (Pixel) instead of bot_global_settings,
  - reads `database.mongo.get_db()` (Pixel's motor client) for the bot-side async path
    and a small sync PyMongo client for the dashboard path,
  - everything importable without Mongo so /admin still renders when the DB is down.

Calls are blocking (requests) - run them in an executor from async code.
"""
import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime

import requests

from utils.log import get_logger
logger = get_logger(__name__)

# --------------------------------------------------------------------------
# Models / settings
# --------------------------------------------------------------------------
GROQ_MODELS = [
    m.strip() for m in os.getenv(
        "GROQ_MODELS", "openai/gpt-oss-120b,llama-3.3-70b-versatile,openai/gpt-oss-20b"
    ).split(",") if m.strip()
]
GROQ_REASONING_EFFORT = os.getenv("GROQ_REASONING_EFFORT", "low").strip()

_OR_RAW = [m.strip() for m in os.getenv("OPENROUTER_MODELS", "openrouter/free").split(",") if m.strip()]


def _is_free(model: str) -> bool:
    return model == "openrouter/free" or model.endswith(":free")


# Safety net: a paid model in the env var is ignored, never used (even with a paid key).
OPENROUTER_MODELS = [m for m in _OR_RAW if _is_free(m)] or ["openrouter/free"]
if any(not _is_free(m) for m in _OR_RAW):
    logger.warning("OPENROUTER_MODELS: ignoring non-free model(s); only ':free' or 'openrouter/free' allowed")

TIMEOUT = float(os.getenv("AGENT_LLM_TIMEOUT", "25"))
_session = requests.Session()

URLS = {
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
}
KEY_PROVIDERS = ("groq", "openrouter", "tavily")
KEY_TIERS = ("free", "paid")
ENV_VARS = {"groq": "GROQ_API_KEY", "openrouter": "OPENROUTER_API_KEY", "tavily": "TAVILY_API_KEY"}

KEYS_COLLECTION = "bot_settings"
KEYS_DOC_ID = "llm_keys"
CACHE_TTL = 30            # seconds; admin changes reach other processes within this
RATE_COOLDOWN = 60        # 429: skip this key+model for a minute
AUTH_COOLDOWN = 600       # 401/402/403: skip this key entirely for ten minutes

_lock = threading.Lock()
_cache = {"at": 0.0, "keys": []}
_rr = {}                  # provider -> round-robin counter
_cool = {}                # (key_id, model or "*") -> (until_ts, "rate" | "auth")


class LLMHTTPError(RuntimeError):
    def __init__(self, status: int, message: str, retry_after: float = 0):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


# --------------------------------------------------------------------------
# DB access (works for both the bot's async motor client and the dashboard's sync client)
# --------------------------------------------------------------------------
def _sync_db():
    """Sync PyMongo client (dashboard side). None if Mongo isn't configured."""
    try:
        from config import settings
        if not settings.MONGO_URI:
            return None
        from pymongo import MongoClient
        return MongoClient(settings.MONGO_URI, serverSelectionTimeoutMS=2000)[settings.MONGO_DB_NAME]
    except Exception as e:  # noqa: BLE001
        logger.warning("llm keys: sync db unavailable: %s", e)
        return None


def invalidate_cache():
    with _lock:
        _cache["at"] = 0.0


def _db_keys() -> list:
    """Keys saved from the admin panel (cached). On a DB error the last known list is kept."""
    now = time.time()
    with _lock:
        if now - _cache["at"] < CACHE_TTL:
            return _cache["keys"]
        stale = _cache["keys"]
    keys = stale
    d = _sync_db()
    if d is not None:
        try:
            doc = d[KEYS_COLLECTION].find_one({"_id": KEYS_DOC_ID}) or {}
            keys = [k for k in doc.get("keys", []) if isinstance(k, dict) and k.get("key") and k.get("id")]
        except Exception as e:  # noqa: BLE001
            logger.warning("llm keys: read failed: %s", e)
    with _lock:
        _cache["keys"] = keys
        _cache["at"] = now
    return keys


def _env_keys(provider: str) -> list:
    raw = os.getenv(ENV_VARS[provider]) or ""
    out = []
    for i, k in enumerate(x.strip() for x in raw.split(",")):
        if k:
            out.append({"id": f"env:{provider}:{i}", "provider": provider, "key": k,
                        "label": "Environment variable", "tier": "free", "enabled": True, "source": "env"})
    return out


def keys_for(provider: str, include_disabled: bool = False) -> list:
    """Every usable key for a provider: panel keys first, then env keys not already saved."""
    out, seen = [], set()
    for k in _db_keys():
        if k.get("provider") != provider:
            continue
        if not include_disabled and not k.get("enabled", True):
            continue
        seen.add(k["key"])
        out.append({**k, "source": "panel"})
    for k in _env_keys(provider):
        if k["key"] not in seen:
            out.append(k)
    return out


def _rotated(provider: str) -> list:
    keys = keys_for(provider)
    if len(keys) < 2:
        return keys
    with _lock:
        n = _rr.get(provider, 0)
        _rr[provider] = n + 1
    n %= len(keys)
    return keys[n:] + keys[:n]


def mask(key: str) -> str:
    key = key or ""
    return ("..." + key[-4:]) if len(key) > 8 else "...."


def list_keys_admin() -> list:
    """Everything for the admin page. Keys are masked - the full key never leaves the server."""
    now = time.time()
    rows = []
    for p in KEY_PROVIDERS:
        for k in keys_for(p, include_disabled=True):
            cool = [v for (kid, _m), v in list(_cool.items()) if kid == k["id"] and v[0] > now]
            status = "off" if not k.get("enabled", True) else (
                "auth" if any(r == "auth" for _, r in cool) else ("rate" if cool else "ok"))
            rows.append({"id": k["id"], "provider": p, "label": k.get("label") or "",
                         "tier": k.get("tier") or "free", "masked": mask(k["key"]),
                         "enabled": k.get("enabled", True), "source": k["source"], "status": status})
    return rows


def add_key(provider: str, key: str, label: str = "", tier: str = "free") -> str:
    """Save a key from the admin panel. Returns '' on success or a short error code."""
    provider = (provider or "").strip().lower()
    key = (key or "").strip()
    label = (label or "").strip()[:40]
    tier = tier if tier in KEY_TIERS else "free"
    if provider not in KEY_PROVIDERS:
        return "provider"
    if not (16 <= len(key) <= 300) or any(c.isspace() or c == "," for c in key):
        return "format"
    d = _sync_db()
    if d is None:
        return "db"
    try:
        doc = d[KEYS_COLLECTION].find_one({"_id": KEYS_DOC_ID}) or {}
        if any(k.get("key") == key for k in doc.get("keys", [])):
            return "duplicate"
        entry = {"id": uuid.uuid4().hex[:10], "provider": provider, "key": key, "label": label,
                 "tier": tier, "enabled": True, "added_at": datetime.utcnow()}
        d[KEYS_COLLECTION].update_one({"_id": KEYS_DOC_ID}, {"$push": {"keys": entry}}, upsert=True)
    except Exception as e:  # noqa: BLE001
        logger.warning("llm keys: add failed: %s", e)
        return "db"
    invalidate_cache()
    return ""


def remove_key(key_id: str) -> bool:
    d = _sync_db()
    if d is None:
        return False
    try:
        d[KEYS_COLLECTION].update_one({"_id": KEYS_DOC_ID}, {"$pull": {"keys": {"id": key_id}}})
    except Exception as e:  # noqa: BLE001
        logger.warning("llm keys: remove failed: %s", e)
        return False
    invalidate_cache()
    return True


def set_key_enabled(key_id: str, enabled: bool) -> bool:
    d = _sync_db()
    if d is None:
        return False
    try:
        d[KEYS_COLLECTION].update_one({"_id": KEYS_DOC_ID, "keys.id": key_id},
                                      {"$set": {"keys.$.enabled": bool(enabled)}})
    except Exception as e:  # noqa: BLE001
        logger.warning("llm keys: toggle failed: %s", e)
        return False
    invalidate_cache()
    return True


def test_key(key_id: str) -> tuple:
    """Cheap live check of one key (no tokens spent). Returns (ok, detail)."""
    found = None
    for p in KEY_PROVIDERS:
        for k in keys_for(p, include_disabled=True):
            if k["id"] == key_id:
                found = k
    if not found:
        return False, "Key not found."
    try:
        if found["provider"] == "groq":
            r = requests.get("https://api.groq.com/openai/v1/models", timeout=10,
                             headers={"Authorization": f"Bearer {found['key']}"})
        elif found["provider"] == "openrouter":
            r = requests.get("https://openrouter.ai/api/v1/auth/key", timeout=10,
                             headers={"Authorization": f"Bearer {found['key']}"})
        else:
            r = requests.post("https://api.tavily.com/search", timeout=10,
                              json={"api_key": found["key"], "query": "test", "max_results": 1})
    except Exception as e:  # noqa: BLE001
        return False, f"Couldn't reach the provider: {type(e).__name__}"
    if r.status_code == 200:
        with _lock:
            for kk in [kk for kk in _cool if kk[0] == key_id]:
                _cool.pop(kk, None)
        return True, "Key works."
    if r.status_code in (401, 403):
        return False, "The provider rejected this key."
    if r.status_code == 429:
        return True, "Key is valid but currently rate limited."
    return False, f"Provider answered HTTP {r.status_code}."


# --------------------------------------------------------------------------
# Cooldowns
# --------------------------------------------------------------------------
def _cooling(key_id: str, model: str, ignore_rate: bool = False) -> bool:
    now = time.time()
    with _lock:
        auth = _cool.get((key_id, "*"))
        if auth and auth[0] > now:
            return True
        if not ignore_rate:
            rate = _cool.get((key_id, model))
            if rate and rate[0] > now:
                return True
    return False


def _note_failure(key_id: str, model: str, err: Exception):
    status = getattr(err, "status", 0)
    now = time.time()
    with _lock:
        if status == 429:
            wait = min(max(getattr(err, "retry_after", 0) or RATE_COOLDOWN, 5), 300)
            _cool[(key_id, model)] = (now + wait, "rate")
        elif status in (401, 402, 403):
            _cool[(key_id, "*")] = (now + AUTH_COOLDOWN, "auth")
            logger.warning("LLM key %s rejected (HTTP %s); skipping it for %ss", key_id, status, AUTH_COOLDOWN)


# --------------------------------------------------------------------------
# Chat
# --------------------------------------------------------------------------
def providers() -> list:
    return [
        {"name": "groq", "url": URLS["groq"], "models": GROQ_MODELS},
        {"name": "openrouter", "url": URLS["openrouter"], "models": OPENROUTER_MODELS},
    ]


def is_configured() -> bool:
    return bool(keys_for("groq") or keys_for("openrouter"))


def _post(provider, key, model, messages, tools, temperature, max_tokens):
    body = {"model": model, "messages": messages, "temperature": temperature}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if max_tokens:
        body["max_tokens"] = max_tokens
    if provider["name"] == "groq" and "gpt-oss" in model and GROQ_REASONING_EFFORT:
        body["reasoning_effort"] = GROQ_REASONING_EFFORT
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    if provider["name"] == "openrouter":
        from branding import name as _brand_name
        headers["X-Title"] = _brand_name()

    for attempt in range(2):
        resp = _session.post(provider["url"], headers=headers, json=body, timeout=TIMEOUT)
        if resp.status_code == 400 and "reasoning_effort" in body:
            body.pop("reasoning_effort")
            continue
        if resp.status_code == 400 and attempt == 0 and (
                "tool_use_failed" in resp.text or "failed_generation" in resp.text):
            continue
        if resp.status_code == 429:
            break
        if resp.status_code in (500, 502, 503, 504) and attempt == 0:
            time.sleep(1)
            continue
        break
    if resp.status_code != 200:
        try:
            retry_after = float(resp.headers.get("retry-after") or 0)
        except ValueError:
            retry_after = 0
        raise LLMHTTPError(resp.status_code,
                           f"{provider['name']}/{model} -> HTTP {resp.status_code}: {resp.text[:200]}",
                           retry_after)
    return resp.json()["choices"][0]["message"]


def chat(messages: list, tools: list = None, temperature: float = 0.3, max_tokens: int = None) -> dict:
    """One completion. Returns the assistant message dict (may contain tool_calls)."""
    if not is_configured():
        raise RuntimeError(
            "No LLM configured (add a Groq/OpenRouter key on the /admin page -> AI Keys, "
            "or set GROQ_API_KEY / OPENROUTER_API_KEY)."
        )
    last = None
    for sweep in range(2):
        tried = 0
        for p in providers():
            keys = _rotated(p["name"])
            for model in p["models"]:
                for k in keys:
                    if _cooling(k["id"], model, ignore_rate=(sweep == 1)):
                        continue
                    tried += 1
                    try:
                        return _post(p, k["key"], model, messages, tools, temperature, max_tokens)
                    except Exception as e:  # noqa: BLE001
                        last = e
                        _note_failure(k["id"], model, e)
                        logger.warning("LLM attempt failed (key %s): %s", k["id"], e)
        if sweep == 0 and (tried == 0 or (last is not None and getattr(last, "status", 0) == 429)):
            time.sleep(15)
            continue
        break
    raise RuntimeError(f"All LLM providers failed. Last error: {last}")


def simple_chat(messages: list, temperature: float = 0.7, max_tokens: int = 600) -> str:
    return (chat(messages, None, temperature, max_tokens).get("content") or "").strip()


# --------------------------------------------------------------------------
# Optional web search (Tavily)
# --------------------------------------------------------------------------
WEB_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "Search the web for current info or facts you're unsure about.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
}


def search_configured() -> bool:
    return bool(keys_for("tavily"))


def web_search(query: str, max_results: int = 5) -> dict:
    keys = _rotated("tavily")
    if not keys:
        return {"error": "Web search isn't configured (no Tavily key)."}
    last = None
    for k in keys:
        if _cooling(k["id"], "search"):
            continue
        try:
            r = requests.post(
                "https://api.tavily.com/search",
                json={"api_key": k["key"], "query": query, "max_results": max_results},
                timeout=8,
            )
            if r.status_code != 200:
                _note_failure(k["id"], "search", LLMHTTPError(
                    429 if r.status_code in (429, 432, 433) else r.status_code, "tavily"))
                last = f"HTTP {r.status_code}"
                continue
            data = r.json()
            return {"results": [
                {"title": x.get("title"), "url": x.get("url"), "content": (x.get("content") or "")[:500]}
                for x in data.get("results", [])
            ]}
        except Exception as e:  # noqa: BLE001
            last = str(e)
    return {"error": f"Search failed: {last or 'all search keys are rate limited right now'}"}


def run_tool_loop(messages: list, tools: list, execute, max_iterations: int = 8,
                  temperature: float = 0.3, max_tokens: int = None) -> str:
    """Generic tool loop. `execute(name, args) -> dict` runs one tool.
    Returns the final assistant text."""
    msgs = list(messages)
    for _ in range(max_iterations):
        msg = chat(msgs, tools, temperature, max_tokens)
        calls = msg.get("tool_calls")
        if not calls:
            return (msg.get("content") or "").strip()
        msgs.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
        for c in calls:
            name = c["function"]["name"]
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            try:
                result = execute(name, args)
            except Exception as e:  # noqa: BLE001
                result = {"error": str(e)}
            msgs.append({"role": "tool", "tool_call_id": c["id"], "name": name,
                         "content": json.dumps(result, default=str)[:6000]})
    return "I hit my tool-call limit before finishing - try asking in smaller steps."
