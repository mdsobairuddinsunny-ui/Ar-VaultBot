import html
import re
import secrets
from datetime import datetime
from urllib.parse import unquote, urlparse

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import db
import postformat
import sender
import sources
from config import ADMIN_IDS, LANGS

router = Router()
router.message.filter(F.from_user.id.in_(ADMIN_IDS))
router.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))

_pending = {}   # token -> detected show info, waiting for a language tap

URL_RE = re.compile(r"https?://[^\s|]+")

OTT_HOSTS = (
    ("jiohotstar", "JioHotstar"),
    ("hotstar", "JioHotstar"),
    ("zee5", "Zee5"),
    ("sunnxt", "SunNXT"),
    ("sonyliv", "SonyLIV"),
)

LANG_WORDS = {
    "bengali": "bengali", "bangla": "bengali", "hindi": "hindi",
    "tamil": "tamil", "telugu": "telugu", "malayalam": "malayalam",
    "kannada": "kannada", "marathi": "marathi", "gujarati": "gujarati",
    "punjabi": "punjabi", "odia": "odia", "oriya": "odia",
    "assamese": "assamese", "bhojpuri": "bhojpuri", "english": "english",
}
LANG_CODES = {
    "bn": "bengali", "hi": "hindi", "ta": "tamil", "te": "telugu",
    "ml": "malayalam", "kn": "kannada", "mr": "marathi", "gu": "gujarati",
    "pa": "punjabi", "or": "odia", "as": "assamese", "bho": "bhojpuri",
}
SCRIPTS = [
    ("\u0980", "\u09ff", "bengali"),
    ("\u0b80", "\u0bff", "tamil"),
    ("\u0c00", "\u0c7f", "telugu"),
    ("\u0d00", "\u0d7f", "malayalam"),
    ("\u0c80", "\u0cff", "kannada"),
    ("\u0a80", "\u0aff", "gujarati"),
    ("\u0a00", "\u0a7f", "punjabi"),
    ("\u0b00", "\u0b7f", "odia"),
    ("\u0900", "\u097f", "hindi"),
]
STOP = {
    "in", "en", "shows", "show", "tv", "tv-shows", "tvshows", "details",
    "detail", "series", "serial", "serials", "watch", "web-series", "home",
    "episodes", "episode", "season", "seasons", "video", "videos",
    "movies", "movie", "sports", "news", "originals", "live",
}
_LANG_RE = re.compile(r"\b(" + "|".join(LANG_WORDS) + r")\b", re.I)


# ---------------- detection ----------------
def lang_from_text(text):
    found = {LANG_WORDS[w.lower()] for w in _LANG_RE.findall(text)}
    found.discard("english")      # often just a menu or subtitle word
    if len(found) == 1:
        return found.pop()
    if len(found) > 1:
        return None
    for lo, hi, lang in SCRIPTS:
        if any(lo <= c <= hi for c in text):
            return lang
    return None


def name_from_url(path):
    """The show name sits in the link, for example /shows/gopal-bhar-1700000125."""
    for seg in path.split("/"):
        s = re.sub(r"-\d{5,}$", "", seg.strip().lower())
        if not s or s in STOP or s in LANG_WORDS:
            continue
        if re.fullmatch(r"[\d-]+", s) or re.match(r"^\d+-\d+", s):
            continue
        if not re.search(r"[^\W\d_]", s):
            continue
        return " ".join(w.capitalize() for w in s.replace("_", "-").split("-") if w)
    return None


def name_from_title(title):
    t = re.split(r"\s[-|\u2013\u2014:]\s|\sWatch\s", title)[0].strip()
    return t[:60] if len(t) >= 2 else None


def _meta(page):
    out = []
    for tag in re.findall(r"<meta\b[^>]*>", page, re.I):
        key = re.search(r'(?:property|name)\s*=\s*["\']([^"\']+)', tag, re.I)
        val = re.search(r'content\s*=\s*"([^"]*)"|content\s*=\s*\'([^\']*)\'', tag, re.I)
        if key and val and key.group(1).lower() in (
            "og:title", "og:description", "description", "twitter:title"
        ):
            out.append(html.unescape(val.group(1) or val.group(2) or ""))
    t = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
    if t:
        out.append(html.unescape(t.group(1)))
    return out


def _hints(page, meta):
    parts = list(meta)
    for v in re.findall(r'"inLanguage"\s*:\s*"([^"]+)"', page):
        v = v.strip().lower()
        v = LANG_CODES.get(v.split("-")[0], v)
        if v not in ("en", "english"):
            parts.append(v)
    return " ".join(parts)


async def _page(url):
    try:
        r = await sources.web.get(url)
        if r.status_code == 200 and "html" in r.headers.get("content-type", ""):
            return r.text
    except Exception:
        pass
    return ""


async def detect(url):
    """Returns a dict with name, ott, language (or None), url. None if the OTT is not supported."""
    p = urlparse(url)
    ott = next((o for k, o in OTT_HOSTS if k in p.netloc.lower()), None)
    if not ott:
        return None
    path = unquote(p.path)
    name = name_from_url(path)
    lang = None
    for seg in path.lower().split("/"):
        if seg in LANG_WORDS and seg != "english":
            lang = LANG_WORDS[seg]
    page = await _page(url)
    meta = _meta(page) if page else []
    if not lang and page:
        lang = lang_from_text(_hints(page, meta))
    if not name and meta:
        name = name_from_title(meta[0])
    return {
        "name": name,
        "ott": ott,
        "language": lang,
        "url": url.split("#")[0],
        "page_ok": bool(page),
    }


async def _save(info, lang):
    e = html.escape
    ok = await db.add_show(info["name"], info["ott"], lang, info["url"], "", "")
    row = await db.q(
        "SELECT id FROM shows WHERE name=? AND ott=?",
        (info["name"], info["ott"]),
        one=True,
    )
    sid = row["id"] if row else "?"
    if not ok:
        return f"⚠️ <b>{e(info['name'])}</b> already exists on {info['ott']} (ID {sid})."
    return (
        "✅ <b>Show added</b>\n"
        f"📺 {e(info['name'])}\n"
        f"🌐 {info['ott']}\n"
        f"🗣 {LANGS[lang]}\n"
        f"🆔 {sid}\n\n"
        "The bot first remembers the episodes that already exist, "
        "then alerts only for newer ones.\n"
        f"Wrong name? Send: <code>/rename {sid} Correct Name</code>"
    )


def _lang_kb(token):
    rows, row = [], []
    for k, label in LANGS.items():
        row.append(InlineKeyboardButton(
            text=label.split(" (")[0], callback_data=f"asl:{token}:{k}"
        ))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="❌ Cancel", callback_data=f"asl:{token}:X")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------------- commands ----------------
@router.message(Command("addshow"), F.text.contains("http"), ~F.text.contains("|"))
async def addshow_url(m: Message, command: CommandObject):
    urls = list(dict.fromkeys(URL_RE.findall(command.args or "")))[:10]
    if not urls:
        return await m.answer("Send: /addshow and the show link")
    await m.answer(f"🔎 Reading {len(urls)} link(s)...")
    for url in urls:
        info = await detect(url)
        if info is None:
            await m.answer(
                "❌ Not supported: " + html.escape(url[:80]) + "\n"
                "Use a link from hotstar.com, zee5.com, sunnxt.com or sonyliv.com"
            )
            continue
        if not info["name"]:
            await m.answer("❌ I could not find the show name in: " + html.escape(url[:80]))
            continue
        if info["language"]:
            await m.answer(await _save(info, info["language"]))
            continue
        token = secrets.token_hex(3)
        _pending[token] = info
        note = ""
        if not info["page_ok"]:
            note = "\n(The OTT page could not be opened from this server, so only the link was used.)"
        await m.answer(
            f"📺 <b>{html.escape(info['name'])}</b>\n🌐 {info['ott']}\n\n"
            f"🗣 Language not found. Tap the language:{note}",
            reply_markup=_lang_kb(token),
        )


@router.callback_query(F.data.startswith("asl:"))
async def pick_language(cb: CallbackQuery):
    _, token, lang = cb.data.split(":")
    info = _pending.pop(token, None)
    if not info:
        return await cb.answer("Expired. Send the link again.", show_alert=True)
    if lang == "X" or lang not in LANGS:
        await cb.message.edit_text("❌ Cancelled.")
        return await cb.answer()
    await cb.message.edit_text(await _save(info, lang))
    await cb.answer("Added ✅")


@router.message(Command("rename"))
async def rename(m: Message, command: CommandObject):
    a = (command.args or "").split(maxsplit=1)
    if len(a) != 2 or not a[0].isdigit():
        return await m.answer("Usage: /rename ID New Name")
    try:
        n = await db.x("UPDATE shows SET name=? WHERE id=?", (a[1].strip(), int(a[0])))
    except Exception:
        return await m.answer("⚠️ A show with that name already exists on this OTT.")
    await m.answer("✅ Renamed." if n else "Show not found.")


@router.message(Command("setyt"))
async def setyt(m: Message, command: CommandObject):
    a = (command.args or "").split(maxsplit=2)
    if len(a) < 2 or not a[0].isdigit():
        return await m.answer(
            "Usage: /setyt ID YOUTUBE_CHANNEL_ID keyword1,keyword2\n"
            "The channel ID starts with UC. Keywords are optional."
        )
    n = await db.x(
        "UPDATE shows SET yt_channel=?, keywords=?, baselined=0 WHERE id=?",
        (a[1], a[2] if len(a) > 2 else "", int(a[0])),
    )
    await m.answer("✅ YouTube source added for promos, spoilers and trailers." if n else "Show not found.")


@router.message(Command("preview"))
async def preview(m: Message, command: CommandObject):
    found = URL_RE.findall(command.args or "")
    if not found:
        return await m.answer("Usage: /preview and a show link")
    info = await detect(found[0])
    if not info or not info["name"]:
        return await m.answer("❌ I could not read that link.")
    show = {
        "name": info["name"],
        "ott": info["ott"],
        "language": info["language"] or "bengali",
    }
    item = sources.Item(
        "episode", "preview", "Sample Episode Name", info["url"],
        datetime.now(sources.IST), "233", "1", [],
    )
    caption, markup = postformat.build(item, show)
    note = "👀 Preview with sample episode data and no thumbnail."
    if not info["language"]:
        note += "\nLanguage was not detected, so Bengali is shown here."
    await m.answer(note)
    await sender.fan_out([m.from_user.id], caption, markup, None)
