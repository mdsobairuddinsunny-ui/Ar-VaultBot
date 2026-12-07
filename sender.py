import asyncio
import hashlib
import io
import json
import logging
import time

import httpx
from PIL import Image, ImageStat

import db
from config import (
    ADMIN_IDS,
    BOT_TOKEN,
    PROXY_URL,
    THUMB_MAX_RATIO,
    THUMB_MIN_RATIO,
    THUMB_MIN_WIDTH,
    THUMB_RETRY_EVERY,
    THUMB_WAIT_SECONDS,
)

log = logging.getLogger("sender")
API = f"https://api.telegram.org/bot{BOT_TOKEN}"
tg_client = httpx.AsyncClient(timeout=60)
img_client = httpx.AsyncClient(
    timeout=20,
    follow_redirects=True,
    proxy=PROXY_URL,
    headers={"User-Agent": "Mozilla/5.0 (Linux; Android 13) Chrome/124 Mobile Safari/537.36"},
)

_STYLE_OK = True          # turns False if Telegram refuses the green button style
_recent = {}              # show_id -> fingerprints of thumbnails already sent


class TgError(Exception):
    def __init__(self, code, desc):
        super().__init__(f"{code}: {desc}")
        self.code = code
        self.desc = desc


class Limiter:
    """Keeps us under Telegram's sending speed limit."""

    def __init__(self, rate):
        self.interval = 1 / rate
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self):
        async with self._lock:
            now = time.monotonic()
            if self._next > now:
                await asyncio.sleep(self._next - now)
            self._next = max(now, self._next) + self.interval


limiter = Limiter(25)


async def tg(method, data=None, files=None, retries=3):
    """Calls the Telegram Bot API. Returns the result or raises TgError."""
    for _ in range(retries):
        await limiter.wait()
        try:
            r = await tg_client.post(f"{API}/{method}", data=data, files=files)
            j = r.json()
        except (httpx.TransportError, ValueError):
            await asyncio.sleep(1.5)
            continue
        if j.get("ok"):
            return j["result"]
        if j.get("error_code") == 429:
            wait = j.get("parameters", {}).get("retry_after", 3)
            await asyncio.sleep(wait + 1)
            continue
        raise TgError(j.get("error_code"), j.get("description", ""))
    raise TgError(0, "network error or rate limited")


def _markup(markup):
    if _STYLE_OK:
        return json.dumps(markup)
    plain = {
        "inline_keyboard": [
            [{k: v for k, v in b.items() if k != "style"} for b in row]
            for row in markup["inline_keyboard"]
        ]
    }
    return json.dumps(plain)


async def send_one(chat_id, caption, markup, photo):
    """
    photo can be: bytes (upload), str (Telegram file_id) or None (text only).
    Returns Telegram's result, or None if it could not be delivered.
    """
    global _STYLE_OK
    for _ in range(3):
        data = {
            "chat_id": str(chat_id),
            "parse_mode": "HTML",
            "reply_markup": _markup(markup),
        }
        files = None
        if photo is None:
            method = "sendMessage"
            data["text"] = caption
            data["link_preview_options"] = json.dumps({"is_disabled": True})
        else:
            method = "sendPhoto"
            data["caption"] = caption
            if isinstance(photo, bytes):
                files = {"photo": ("thumb.jpg", photo)}
            else:
                data["photo"] = photo
        try:
            return await tg(method, data, files)
        except TgError as e:
            d = e.desc.lower()
            if e.code == 400 and _STYLE_OK and ("style" in d or "parse inline keyboard" in d):
                _STYLE_OK = False        # this Telegram version has no colored buttons
                log.warning("Green button style refused, using normal buttons")
                continue
            if e.code == 400 and photo is not None and (
                "photo" in d or "image" in d or "dimension" in d
            ):
                log.warning("Telegram refused the photo (%s), sending text only", e.desc)
                photo = None
                continue
            if e.code == 403 or "chat not found" in d or "deactivated" in d or "kicked" in d:
                await db.mark_unreachable(chat_id)
            else:
                log.warning("send to %s failed: %s", chat_id, e)
            return None
        except Exception as e:
            log.warning("send to %s error: %s", chat_id, e)
            return None
    return None


async def fan_out(chat_ids, caption, markup, img):
    """
    Sends one notification to many chats. The image is uploaded once,
    then Telegram's file_id is reused for everyone else. Returns how many got it.
    """
    if not chat_ids:
        return 0
    photo = img
    delivered = 0
    i = 0
    while i < len(chat_ids):
        res = await send_one(chat_ids[i], caption, markup, photo)
        i += 1
        if res is not None:
            delivered += 1
            if isinstance(photo, bytes) and res.get("photo"):
                photo = res["photo"][-1]["file_id"]
            break

    sem = asyncio.Semaphore(15)

    async def one(cid):
        async with sem:
            return await send_one(cid, caption, markup, photo)

    results = await asyncio.gather(*(one(c) for c in chat_ids[i:]))
    delivered += sum(1 for r in results if r is not None)
    return delivered


# ---------------- thumbnail picker ----------------
def _check(data, recent):
    """
    Judges one downloaded image. Returns (image_bytes, fingerprint, reason).
    image_bytes is None when the image is rejected.
    """
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:
        return None, None, "not a readable image"

    w, h = img.size
    if w < THUMB_MIN_WIDTH:
        return None, None, f"too small ({w}x{h})"
    ratio = w / h
    if ratio < THUMB_MIN_RATIO or ratio > THUMB_MAX_RATIO:
        return None, None, f"not horizontal 16:9 style ({w}x{h})"

    small = img.convert("L").resize((32, 18))
    if ImageStat.Stat(small).stddev[0] < 6:
        return None, None, "blank or grey placeholder"

    fp = hashlib.md5(small.tobytes()).hexdigest()
    if fp in recent:
        return None, None, "same image as an earlier post (generic banner)"

    out = data
    needs_convert = (
        img.format not in ("JPEG", "PNG")
        or img.mode not in ("RGB", "L")
        or len(data) > 9_500_000
        or w + h > 9000
    )
    if needs_convert:
        im = img.convert("RGB")
        longest = max(w, h)
        if longest > 2560:
            scale = 2560 / longest
            im = im.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=95, subsampling=0)
        out = buf.getvalue()
    return out, fp, "ok"


async def fetch_image(urls, show_id=None):
    """
    One pass over the candidate links, best first.
    Returns the original image bytes of the first good one, or None.
    """
    recent = _recent.get(show_id, []) if show_id is not None else []
    for u in urls:
        try:
            r = await img_client.get(u)
        except Exception as e:
            log.debug("thumb %s failed: %s", u, e)
            continue
        if r.status_code != 200:
            continue
        if not r.headers.get("content-type", "").startswith("image"):
            continue
        data = r.content
        if len(data) < 5_000:
            continue
        out, fp, reason = await asyncio.to_thread(_check, data, recent)
        if out is None:
            log.info("thumb rejected: %s | %s", reason, u[:90])
            continue
        if show_id is not None:
            lst = _recent.setdefault(show_id, [])
            lst.append(fp)
            del lst[:-8]
        return out
    return None


async def get_thumbnail(urls, show_id=None):
    """
    Keeps trying for up to THUMB_WAIT_SECONDS, because OTTs sometimes publish
    the episode a little before its thumbnail is ready.
    Returns image bytes, or None (then the notification goes out as text).
    """
    if not urls:
        return None
    deadline = time.monotonic() + THUMB_WAIT_SECONDS
    while True:
        img = await fetch_image(urls, show_id)
        if img:
            return img
        if time.monotonic() + THUMB_RETRY_EVERY > deadline:
            return None
        await asyncio.sleep(THUMB_RETRY_EVERY)


async def notify_admins(text):
    for a in ADMIN_IDS:
        try:
            await tg("sendMessage", {"chat_id": str(a), "text": text, "parse_mode": "HTML"})
        except Exception:
            pass
