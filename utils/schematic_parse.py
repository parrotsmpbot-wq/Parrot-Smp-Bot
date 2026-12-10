"""
Schematic auto-posting: pure helpers (no Discord, no database), so they are easy to test.

  parse_message(text)          -> {"title", "creator", "sn"}   (rule based, pass 1)
  ai_extract(text)             -> same dict from the AI helper (pass 2, blocking call)
  extract(text)                -> rules first, AI only for what is still missing
  apply_template(...)          -> fills "Title Here" / "Creator Here" in a dashboard template
  build_filename(...)          -> safe renamed file name
  convert_emojis(...)          -> :name: -> <:name:id> / <a:name:id> using the server's emojis
  render_post(...)             -> the final plain-text message
"""
import json
import logging
import re

logger = logging.getLogger(__name__)

ALLOWED_EXTS = (".litematic", ".schem", ".nbt")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
MAX_MESSAGE = 2000

TITLE_PH = "Title Here"
CREATOR_PH = "Creator Here"
SN_PH = "SN Here"
POSTER_PH = "Poster Here"
UNKNOWN_CREATOR = "Unknown"

DEFAULT_TITLE_FORMAT = TITLE_PH
DEFAULT_CREATOR_FORMAT = f"Original Creator: {CREATOR_PH}"
DEFAULT_FILENAME_FORMAT = f"{TITLE_PH} - {CREATOR_PH}"

# <:name:123> / <a:name:123> / :name:
_EMOJI_TOKEN = r"(?:<a?:\w{2,32}:\d{15,25}>|:\w{2,32}:)"
_LEADING_JUNK = re.compile(rf"^(?:\s|{_EMOJI_TOKEN}|[^\w\s])+")
_TRAILING_JUNK = re.compile(rf"(?:\s|{_EMOJI_TOKEN}|[^\w\s)\]])+$")
_MENTION = re.compile(r"<@[!&]?\d+>")

_SN_RE = re.compile(r"\bS\s*/?\s*N\s*[:#\-]?\s*(\d{1,9})\b", re.I)

# lines that are never title / creator (credit warnings, brand names)
_BOILERPLATE = [
    re.compile(r"^\W*donut\s+schematics?\W*$", re.I),
    re.compile(r"scammer|blacklist", re.I),
    re.compile(r"without\s+credit", re.I),
    re.compile(r"taking\s+this\s+schematic", re.I),
]

_CREATOR_LABELS = [  # highest priority first
    re.compile(r"^\W*original\s+creator\s*[:\-]\s*(.+)$", re.I),
    re.compile(r"^\W*creator\s*[:\-]\s*(.+)$", re.I),
    re.compile(r"^\W*credits?\s*[:\-]\s*(.+)$", re.I),
    re.compile(r"^\W*(?:made|built|created|designed)\s+by\s*[:\-]?\s*(.+)$", re.I),
    re.compile(r"^\W*by\s*[:\-]\s*(.+)$", re.I),
]
_TITLE_LABEL = re.compile(r"^\W*(?:schematic\s+)?(?:title|name)\s*[:\-]\s*(.+)$", re.I)
_INLINE_MADE_BY = re.compile(r"\s+(?:made|built|created|designed)\s+by\s*[:\-]?\s*(\S.*)$", re.I)
_ANY_LABEL = re.compile(
    r"^\W*(?:original\s+creator|creator|credits?|made\s+by|built\s+by|created\s+by|designed\s+by|by|"
    r"(?:schematic\s+)?title|(?:schematic\s+)?name|sn|s/n)\s*[:\-#]", re.I)


def _is_boilerplate(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    if len(s) > 2 and s.startswith("`") and s.endswith("`"):
        return True
    return any(p.search(s) for p in _BOILERPLATE)


def clean_creator(raw: str) -> str:
    """'@itzflowy' -> 'itzflowy'; drops mentions that cannot be resolved, markdown and trailing junk."""
    s = _MENTION.sub("", raw or "")
    s = re.sub(r"[`*_~|]", "", s)
    s = s.strip().lstrip("@").strip()
    s = re.split(r"\s{2,}|\s[|/•·]\s", s)[0].strip()
    s = s.strip(" .,;:-–—")
    return s[:64]


def clean_title(raw: str) -> str:
    s = _MENTION.sub("", raw or "")
    s = re.sub(r"[*_~|`]", "", s)
    s = _LEADING_JUNK.sub("", s)
    s = _TRAILING_JUNK.sub("", s)
    s = re.sub(r"\s+", " ", s).strip(" -–—:|")
    return s[:100]


def parse_message(text: str) -> dict:
    """Rule based extraction. Missing parts are None."""
    out = {"title": None, "creator": None, "sn": None}
    text = (text or "").replace("\r", "")
    m = _SN_RE.search(text)
    if m:
        out["sn"] = int(m.group(1))

    lines = [ln for ln in text.split("\n") if ln.strip()]
    # creator: first label by priority
    for pat in _CREATOR_LABELS:
        for ln in lines:
            if _is_boilerplate(ln):
                continue
            mm = pat.match(ln.strip())
            if mm:
                c = clean_creator(mm.group(1))
                if c:
                    out["creator"] = c
                    break
        if out["creator"]:
            break

    # title: labelled line, else the first real line
    title = None
    for ln in lines:
        mm = _TITLE_LABEL.match(ln.strip())
        if mm and not _is_boilerplate(ln):
            title = mm.group(1)
            break
    inline_creator = None
    if title is None:
        for ln in lines:
            if _is_boilerplate(ln) or _ANY_LABEL.match(ln.strip()) or _SN_RE.fullmatch(ln.strip()):
                continue
            title = ln
            break
    if title is not None:
        mm = _INLINE_MADE_BY.search(title)
        if mm:
            inline_creator = clean_creator(mm.group(1))
            title = title[:mm.start()]
        t = clean_title(title)
        out["title"] = t or None
    if inline_creator:
        if not out["creator"]:
            out["creator"] = inline_creator
        elif out["creator"].lower() == inline_creator.lower():
            out["creator"] = inline_creator      # same name: keep the spelling with the proper capitals
    return out


_AI_PROMPT = (
    "You read the text of a forwarded Discord message that accompanies a Minecraft schematic. Every forward "
    "has a different layout, so read it like a person. Find (1) the schematic's TITLE and (2) the CREATOR, "
    "the person who built or made it.\n"
    "Rules:\n"
    "- The title can be on any line. It is the name of the build, for example 'Stash Pale with Regear and stasis'. "
    "Remove emoji codes like :emoji_129:, decoration, and any 'made by ...' tail from the title.\n"
    "- The creator can appear as 'Made By', 'By', 'Creator', 'Original Creator', 'Credits', 'Built by', a @handle "
    "or just a name near the title. Return the name only, without @. If 'Original Creator' is given, use it. "
    "Never return a server name, brand name, or a seller/reposter.\n"
    "- Ignore advertising, invite links, credit warnings, threats of blacklists, and brand lines like "
    "'Donut Schematics'.\n"
    "- If the text has a serial number (SN, S/N, #), return it as an integer, otherwise null.\n"
    "- Copy the title and creator exactly as written in the text. Never invent or guess a name. "
    "Use null when something is not in the text.\n"
    "Reply with JSON only, no other words, exactly in this shape: "
    '{"title": "...", "creator": "...", "sn": null}.\n'
    "Example input:\n"
    ":emoji_129: Stash Pale with Regear and stasis Made By ItzFlowy\n Donut Schematics\n"
    "`Taking This Schematic and posting it in your own server without credit will result in scammer role`\n"
    " Original Creator: @itzflowy\nSN:133\n"
    'Example output: {"title": "Stash Pale with Regear and stasis", "creator": "ItzFlowy", "sn": 133}'
)


def parse_ai_reply(reply: str) -> dict:
    out = {"title": None, "creator": None, "sn": None}
    s = (reply or "").strip()
    s = re.sub(r"^```(?:json)?|```$", "", s, flags=re.I | re.M).strip()
    a, b = s.find("{"), s.rfind("}")
    if a < 0 or b <= a:
        return out
    try:
        d = json.loads(s[a:b + 1])
    except ValueError:
        return out
    if not isinstance(d, dict):
        return out
    t = clean_title(str(d.get("title") or ""))
    c = clean_creator(str(d.get("creator") or ""))
    out["title"] = t or None
    out["creator"] = c or None
    try:
        sn = d.get("sn")
        out["sn"] = int(sn) if sn not in (None, "", False) and 0 < int(sn) < 10**9 else None
    except (TypeError, ValueError):
        pass
    return out


def ai_extract(text: str) -> dict:
    """Blocking (uses utils.llm). Never raises: returns all-None on any failure."""
    try:
        from utils import llm
        if not llm.is_configured():
            return {"title": None, "creator": None, "sn": None}
        reply = llm.simple_chat(
            [{"role": "system", "content": _AI_PROMPT},
             {"role": "user", "content": (text or "")[:3000]}],
            temperature=0.0, max_tokens=200)
        return parse_ai_reply(reply)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"schematic AI extract failed: {e}")
        return {"title": None, "creator": None, "sn": None}


def _norm(t: str) -> str:
    return re.sub(r"\W+", "", (t or "").lower())


def _in_text(value: str, text: str) -> bool:
    """True when the AI's answer really appears in the message (ignores case and punctuation)."""
    v = _norm(value)
    return bool(v) and v in _norm(text)


def extract(text: str, use_ai: bool = True) -> dict:
    """AI first: it reads any layout. An AI answer that is not in the text is thrown away (no invented names).
    The rules fill in whatever the AI missed, and do the whole job when the AI is off or fails.
    The SN comes from the rules when the text has an explicit 'SN:' (exact), else from the AI."""
    rules = parse_message(text)
    res = {"title": None, "creator": None, "sn": rules["sn"]}
    if use_ai:
        ai = ai_extract(text)
        for k in ("title", "creator"):
            if ai.get(k) and _in_text(ai[k], text):
                res[k] = ai[k]
        if res["sn"] is None and ai.get("sn") and re.search(r"\b%d\b" % ai["sn"], text):
            res["sn"] = ai["sn"]
    for k in ("title", "creator"):
        if not res[k]:
            res[k] = rules[k]
    return res


def apply_template(template: str, placeholder: str, value: str, default: str) -> str:
    """Replace the placeholder words (case-insensitive) with the value. A blank template uses the default."""
    tpl = (template or "").strip() or default
    pat = re.compile(re.escape(placeholder), re.I)
    if pat.search(tpl):
        return pat.sub(lambda _m: value, tpl)
    return tpl


_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(text: str, limit: int = 100) -> str:
    s = re.sub(_EMOJI_TOKEN, "", text or "")
    s = _ILLEGAL.sub("", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:limit].strip(" .")


def file_ext(filename: str) -> str:
    low = (filename or "").lower()
    for e in ALLOWED_EXTS:
        if low.endswith(e):
            return e
    return ""


def build_filename(fmt: str, title: str, creator: str, sn, ext: str) -> str:
    tpl = (fmt or "").strip() or DEFAULT_FILENAME_FORMAT
    tpl = re.sub(re.escape(TITLE_PH), lambda _m: title, tpl, flags=re.I)
    tpl = re.sub(re.escape(CREATOR_PH), lambda _m: creator, tpl, flags=re.I)
    tpl = re.sub(re.escape(SN_PH), lambda _m: str(sn if sn is not None else ""), tpl, flags=re.I)
    base = safe_name(tpl, 100) or "schematic"
    return base + (ext if ext in ALLOWED_EXTS else "")


_COLON_EMOJI = re.compile(r"(?<![<\w]):(\w{2,32}):(?!\d{15,25}>)")


def convert_emojis(text: str, emojis) -> str:
    """':name:' -> '<:name:id>' / '<a:name:id>'. `emojis` = iterable of (name, id, animated).
    Exact (case-sensitive) match first, then case-insensitive. Unknown names stay as typed."""
    items = list(emojis or [])
    exact = {n: (i, a) for n, i, a in items}
    lower = {}
    for n, i, a in items:
        lower.setdefault(n.lower(), (n, i, a))

    def repl(m):
        name = m.group(1)
        if name in exact:
            i, a = exact[name]
            return f"<{'a' if a else ''}:{name}:{i}>"
        hit = lower.get(name.lower())
        if hit:
            n, i, a = hit
            return f"<{'a' if a else ''}:{n}:{i}>"
        return m.group(0)
    return _COLON_EMOJI.sub(repl, text or "")


def render_post(pair: dict, title: str, creator: str, sn, description: str = None, emojis=(), poster_id=None) -> str:
    """The plain-text message, top to bottom: [header], title, [header], description, creator, poster, SN.
    The header sits above the title, or under it when the pair's header_position is "below".
    The description always goes right under the title (under the header when the header is below). Under 2000 chars."""
    header = (pair.get("header") or "").strip()
    below = pair.get("header_position") == "below"
    top = []
    if header and not below:
        top.append(header)
    top.append(apply_template(pair.get("title_format"), TITLE_PH, title, DEFAULT_TITLE_FORMAT))
    if header and below:
        top.append(header)
    after = [apply_template(pair.get("creator_format"), CREATOR_PH, creator, DEFAULT_CREATOR_FORMAT)]
    # optional "who forwarded it" line right under the creator: only when the pair has a poster format and a poster is known
    poster_fmt = (pair.get("poster_format") or "").strip()
    if poster_fmt and str(poster_id or "").isdigit():
        after.append(apply_template(poster_fmt, POSTER_PH, f"<@{poster_id}>", poster_fmt))
    top = [convert_emojis(x, emojis) for x in top]
    after = [convert_emojis(x, emojis) for x in after]
    if sn is not None and pair.get("show_sn", True) is not False:   # pair option: hide the SN line
        after.append(f"SN:{sn}")
    desc = ((pair.get("description") if description is None else description) or "").strip()
    desc = convert_emojis(desc, emojis)
    budget = MAX_MESSAGE - len("\n".join(top + after)) - 2
    if desc and budget > 0 and len(desc) > budget:
        desc = desc[:max(0, budget - 1)].rstrip() + "…"
    elif desc and budget <= 0:
        desc = ""
    head = "\n".join(top)
    mid = f"\n{desc}\n\n" if desc else "\n"   # blank line between the description and the creator
    return (head + mid + "\n".join(after))[:MAX_MESSAGE]
