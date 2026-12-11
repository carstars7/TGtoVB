#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TGtoVB — فوروارد خودکار پست‌های یک کانال تلگرام به کانال وایب (Vibe)

چطور کار می‌کند؟
  سمت تلگرام : getUpdates با long polling (نیازی به وبهوک یا سرور عمومی نیست)
  سمت وایب    : ارسال از طریق Bot API سازگار با تلگرام (api.vibegram.chat)

پیش‌نیاز:
  • ربات تلگرام باید ادمین کانال مبدأ باشد (تا پست‌ها دریافت شوند).
  • ربات وایب باید ادمین کانال مقصد باشد (تا پست‌ها ارسال شوند).

همه‌چیز رایگان است: Bot API تلگرام رایگان است، Bot API وایب رایگان است و
این برنامه به هیچ سرور پولی نیاز ندارد — روی کامپیوتر/گوشی خودتان یا
هر میزبان رایگان دیگری (مثلاً GitHub Actions) اجرا می‌شود.

usage:
  python forwarder.py            # اجرای دائمی (شنود پیوسته)
  python forwarder.py --once     # یک نوبت دریافت و فوروارد، سپس خروج (مناسب cron)
  python forwarder.py --check    # فقط بررسی توکن‌ها و دسترسی‌ها، بدون فوروارد
"""

from __future__ import annotations

import argparse
import bisect
import html
import json
import logging
import mimetypes
import os
import signal
import sys
import time
from pathlib import Path

import requests

log = logging.getLogger("TGtoVB")

DEFAULTS = dict(
    TG_API_BASE="https://api.telegram.org",
    VIBE_API_BASE="https://api.vibegram.chat",
    TG_CHANNEL="@car_stars_7",
    VIBE_CHANNEL="@car_stars_7",
    POLL_TIMEOUT=50,
    SEND_DELAY=1.0,
    START_MODE="latest",
    STATE_FILE="state.json",
    LOG_LEVEL="INFO",
)

# محدودیت دانلود فایل از Bot API تلگرام (بدون سرور محلی)
MAX_TG_DOWNLOAD = 20 * 1024 * 1024
# حداکثر تعداد مپ پیام‌ها برای مدیریت ویرایش‌ها
MAX_MAP_ENTRIES = 5000

# خطاهایی که نشان‌دهنده اشتباه پیکربندی‌اند (توکن/آیدی/حق ادمین) → خروج فوری
FATAL_HINTS = (
    "unauthorized",
    "chat not found",
    "bot was kicked",
    "not enough rights",
    "have no rights",
    "chat_id is invalid",
    "chat_id_invalid",
    "invalid chat id",
    "user not found",
    "participant_id_invalid",
    "user is deactivated",
    "chat write forbidden",
    "bot was blocked",
)
# خطاهای مربوط به parse کردن HTML → ارسال مجدد بدون قالب‌بندی
PARSE_HINTS = (
    "parse",
    "entity",
    "unsupported start tag",
    "can't find end of the entity",
)

CFG: dict = {}  # پس از configure() پر می‌شود


def gh_notice(msg: str) -> None:
    """ثبت پیام در annotation های گیت‌هاب اکشن (فقط در CI) تا قابل خواندن باشند."""
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::notice::{msg}", flush=True)


def gh_error(msg: str) -> None:
    """ثبت خطا در annotation های گیت‌هاب اکشن (فقط در CI)."""
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::error::{msg}", flush=True)


class ApiError(Exception):
    def __init__(self, where: str, code, description: str):
        super().__init__(f"{where}: {code} {description}")
        self.where = where
        self.code = code
        self.description = description or ""

    @property
    def is_fatal_config(self) -> bool:
        d = self.description.lower()
        return any(h in d for h in FATAL_HINTS)

    @property
    def is_parse_error(self) -> bool:
        d = self.description.lower()
        return any(h in d for h in PARSE_HINTS)


# ---------------------------------------------------------------------------
# پیکربندی
# ---------------------------------------------------------------------------

def load_dotenv(path: str = ".env") -> None:
    """خواندن .env بدون وابستگی اضافه؛ متغیرهای موجود در محیط مقدم‌اند."""
    p = Path(path)
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def configure() -> None:
    load_dotenv()

    def env(name, default=None, required=False):
        val = os.environ.get(name, default)
        if required and not val:
            log.error("متغیر %s تنظیم نشده است (در فایل .env آن را قرار دهید)", name)
            sys.exit(1)
        return val

    level = str(env("LOG_LEVEL", DEFAULTS["LOG_LEVEL"])).upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )

    CFG.update(
        tg_token=env("TELEGRAM_BOT_TOKEN", required=True),
        vibe_token=env("VIBE_BOT_TOKEN", required=True),
        tg_base=str(env("TG_API_BASE", DEFAULTS["TG_API_BASE"])).rstrip("/"),
        vibe_base=str(env("VIBE_API_BASE", DEFAULTS["VIBE_API_BASE"])).rstrip("/"),
        tg_channel=str(env("TG_CHANNEL", DEFAULTS["TG_CHANNEL"])),
        vibe_channel=str(env("VIBE_CHANNEL", DEFAULTS["VIBE_CHANNEL"])),
        poll_timeout=int(env("POLL_TIMEOUT", DEFAULTS["POLL_TIMEOUT"])),
        send_delay=float(env("SEND_DELAY", DEFAULTS["SEND_DELAY"])),
        start_mode=str(env("START_MODE", DEFAULTS["START_MODE"])).lower(),
        state_file=Path(str(env("STATE_FILE", DEFAULTS["STATE_FILE"]))),
    )
    if CFG["start_mode"] not in ("latest", "history"):
        log.warning("START_MODE نامعتبر است؛ latest در نظر گرفته شد")
        CFG["start_mode"] = "latest"


# ---------------------------------------------------------------------------
# فراخوانی API
# ---------------------------------------------------------------------------

def call_api(base, token, method, payload=None, files=None, timeout=(15, 60),
             max_attempts=3, where="api"):
    url = f"{base}/bot{token}/{method}"
    attempt, delay = 0, 2.0
    while True:
        attempt += 1
        try:
            if files is not None:
                r = requests.post(url, data=payload or {}, files=files, timeout=timeout)
            else:
                r = requests.post(url, json=payload or {}, timeout=timeout)
        except requests.RequestException as e:
            msg = str(e).replace(token, "***")
            if max_attempts and attempt >= max_attempts:
                raise ApiError(where, 0, f"خطای شبکه: {msg}")
            log.warning("خطای شبکه در %s — تلاش %d/%s", where, attempt,
                        max_attempts or "∞")
            time.sleep(delay)
            delay = min(delay * 2, 60)
            continue

        # محدودیت نرخ یا خطای سرور → تلاش مجدد
        if r.status_code == 429 or r.status_code >= 500:
            wait = delay
            try:
                wait = int(r.json().get("parameters", {}).get("retry_after") or wait)
            except Exception:
                pass
            if max_attempts and attempt >= max_attempts:
                raise ApiError(where, r.status_code, f"HTTP {r.status_code}")
            log.warning("پاسخ %d از %s — %s ثانیه صبر می‌شود",
                        r.status_code, where, wait)
            time.sleep(wait)
            delay = min(delay * 2, 60)
            continue

        try:
            body = r.json()
        except Exception:
            raise ApiError(where, r.status_code, f"پاسخ نامعتبر (HTTP {r.status_code})")
        if not body.get("ok"):
            desc = str(body.get("description", "خطای ناشناخته")).replace(token, "***")
            raise ApiError(where, body.get("error_code", r.status_code), desc)
        return body.get("result")


def tg(method, payload=None, **kw):
    return call_api(CFG["tg_base"], CFG["tg_token"], method, payload,
                    where=f"تلگرام/{method}", **kw)


def vibe(method, payload=None, files=None, **kw):
    return call_api(CFG["vibe_base"], CFG["vibe_token"], method, payload,
                    files=files, timeout=(15, 180),
                    where=f"وایب/{method}", **kw)


def get_updates(offset=None, timeout=None, max_attempts=3):
    """دریافت آپدیت‌ها از تلگرام (long polling)."""
    t = CFG["poll_timeout"] if timeout is None else timeout
    payload = {
        "allowed_updates": ["channel_post", "edited_channel_post"],
        "timeout": t,
    }
    if offset is not None:
        payload["offset"] = offset
    return tg("getUpdates", payload,
              timeout=(15, t + 25), max_attempts=max_attempts) or []


# ---------------------------------------------------------------------------
# تبدیل entities تلگرام به HTML (آفست‌ها در UTF-16 هستند)
# ---------------------------------------------------------------------------

def _utf16_offsets(text: str):
    """لیست آفست UTF-16 برای هر اندیس پایتون (+ مقدار انتهای متن)."""
    offsets, off = [], 0
    for ch in text:
        offsets.append(off)
        off += 2 if ord(ch) > 0xFFFF else 1
    offsets.append(off)
    return offsets


def _tags_for(entity, text, start, end):
    """(باز و بسته HTML) برای entity، یا None اگر پشتیبانی نشود."""
    t = entity.get("type")
    simple = {
        "bold": ("<b>", "</b>"),
        "italic": ("<i>", "</i>"),
        "underline": ("<u>", "</u>"),
        "strikethrough": ("<s>", "</s>"),
        "code": ("<code>", "</code>"),
        "pre": ("<pre>", "</pre>"),
        "blockquote": ("<blockquote>", "</blockquote>"),
        "expandable_blockquote": ("<blockquote>", "</blockquote>"),
    }
    if t in simple:
        return simple[t]
    if t in ("text_link", "url"):
        href = entity.get("href") or text[start:end]
        if href:
            return (f'<a href="{html.escape(href, quote=True)}">', "</a>")
    if t == "mention":
        target = text[start:end].lstrip("@")
        if target and " " not in target:
            return (f'<a href="https://t.me/{html.escape(target, quote=True)}">', "</a>")
    if t == "text_mention":
        user = entity.get("user") or {}
        uname = user.get("username")
        if uname:
            return (f'<a href="https://t.me/{html.escape(uname, quote=True)}">', "</a>")
        # بدون یوزرنیم → متن ساده (لینک tg:// در وایب ممکن است پشتیبانی نشود)
        return None
    # hashtag، casquat، phone، email، spoiler، custom_emoji و … → متن ساده
    return None


def entities_to_html(text: str, entities) -> str:
    """تبدیل متن + entities تلگرام به HTML امن؛ در صورت شکست، caller بدون parse_mode می‌فرستد."""
    if not text:
        return ""
    if not entities:
        return html.escape(text, quote=False)

    u16 = _utf16_offsets(text)
    opens, closes = [], []
    for e in entities:
        length = int(e.get("length") or 0)
        offset = int(e.get("offset") or 0)
        if length <= 0:
            continue
        s = bisect.bisect_left(u16, offset)
        en = bisect.bisect_left(u16, offset + length)
        if en <= s or s >= len(text):
            continue
        tags = _tags_for(e, text, s, en)
        if not tags:
            continue
        o, c = tags
        opens.append((s, en, o, c))
        closes.append((en, s, o, c))

    if not opens:
        return html.escape(text, quote=False)

    # رویدادها: در یک موقعیت اول closeها (درونی‌ترین اول)، سپس openها (بیرونی‌ترین اول)
    events = [(s, 1, o, c, en, s) for (s, en, o, c) in opens]
    events += [(en, 0, o, c, en, s) for (en, s, o, c) in closes]
    events.sort(key=lambda t: (t[0], t[1], -(t[5] if t[1] == 0 else t[4])))

    out, stack, cur = [], [], 0
    for pos, kind, o, c, _en, _s in events:
        if pos > cur:
            out.append(html.escape(text[cur:pos], quote=False))
            cur = pos
        if kind == 1:
            out.append(o)
            stack.append(c)
        else:
            # بستن تا خود entity (در حالت هم‌پوشانی هم HTML متعادل می‌ماند)
            if c in stack:
                while stack:
                    cc = stack.pop()
                    out.append(cc)
                    if cc == c:
                        break
    if cur < len(text):
        out.append(html.escape(text[cur:], quote=False))
    while stack:
        out.append(stack.pop())
    return "".join(out)


# ---------------------------------------------------------------------------
# ابزارها
# ---------------------------------------------------------------------------

def matches_channel(chat, configured: str) -> bool:
    cfg = (configured or "").strip()
    if not cfg:
        return False
    if cfg.startswith("@"):
        return (chat.get("username") or "").lower() == cfg[1:].lower()
    if cfg.lstrip("-").isdigit():
        return str(chat.get("id")) == cfg
    return (chat.get("username") or "").lower() == cfg.lower()


def original_link(post) -> str | None:
    chat = post.get("chat") or {}
    mid = post.get("message_id")
    uname = chat.get("username")
    if uname and mid:
        return f"https://t.me/{uname}/{mid}"
    cid = str(chat.get("id") or "")
    if cid.startswith("-100") and mid:
        return f"https://t.me/c/{cid[4:]}/{mid}"
    return None


def human_size(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# ---------------------------------------------------------------------------
# ارسال به وایب
# ---------------------------------------------------------------------------

def send_text_block(chat_id, text, entities=None, key="text", extra=None,
                    method="sendMessage"):
    """ارسال/ویرایش متن؛ با HTML و fallback به متن ساده هنگام خطای parse."""
    if not text:
        text = " "
    payload = {"chat_id": chat_id}
    if extra:
        payload.update(extra)

    if entities:
        payload[key] = entities_to_html(text, entities)
        payload["parse_mode"] = "HTML"
        try:
            res = vibe(method, payload)
        except ApiError as e:
            if not e.is_parse_error:
                raise
            log.warning("خطای parse در %s — ارسال بدون قالب‌بندی", method)
            payload.pop("parse_mode", None)
            payload[key] = text
            res = vibe(method, payload)
    else:
        payload[key] = text
        res = vibe(method, payload)

    time.sleep(CFG["send_delay"])
    return res


def download_tg(media):
    """دانلود فایل از تلگرام؛ خروجی (bytes, filename, mime) یا None اگر بزرگ‌تر از حد مجاز."""
    size = int(media.get("file_size") or 0)
    if size and size > MAX_TG_DOWNLOAD:
        return None
    info = tg("getFile", {"file_id": media.get("file_id")})
    fp = info.get("file_path") or ""
    url = f"{CFG['tg_base']}/file/bot{CFG['tg_token']}/{fp}"
    try:
        r = requests.get(url, timeout=(15, 180))
        r.raise_for_status()
    except requests.RequestException as e:
        raise ApiError("تلگرام/file", 0, str(e).replace(CFG["tg_token"], "***"))
    data = r.content
    if len(data) > MAX_TG_DOWNLOAD:
        return None
    name = fp.rsplit("/", 1)[-1] or "file"
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return data, name, mime


def send_fallback_text(post, description, name=None, size=None):
    """آخرین راه: متن ساده + لینک پست اصلی."""
    lines = []
    if description:
        lines.append(description)
    if name:
        suffix = f" ({human_size(size)})" if size else ""
        lines.append(f"📎 {name}{suffix}")
    link = original_link(post)
    if link:
        lines.append(f"🔗 مشاهده در تلگرام: {link}")
    return send_text_block(CFG["vibe_channel"], "\n".join(lines))


def send_media(chat_id, media, caption, caption_entities, post, kind):
    """دانلود از تلگرام و آپلود در وایب؛ با زنجیره fallback برای روش‌های ارسال."""
    dl = download_tg(media)
    if dl is None:
        size = media.get("file_size")
        log.warning("فایل بزرگ‌تر از %sMB است → ارسال لینک",
                    MAX_TG_DOWNLOAD // (1024 * 1024))
        return send_fallback_text(post, caption, name=f"{kind} (خیلی بزرگ)", size=size)

    data, name, mime = dl

    # زنجیره روش‌ها: روش تخصصی، سپس document، سپس متن
    chains = {
        "photo": [("sendPhoto", "photo"), ("sendDocument", "document")],
        "video": [("sendVideo", "video"), ("sendDocument", "document")],
        "animation": [("sendAnimation", "animation"), ("sendDocument", "document")],
        "document": [("sendDocument", "document")],
        "audio": [("sendAudio", "audio"), ("sendDocument", "document")],
        "voice": [("sendVoice", "voice"), ("sendDocument", "document")],
        "video_note": [("sendVideoNote", "video_note")],
        "sticker": [("sendSticker", "sticker"), ("sendDocument", "document")],
    }
    supports_caption = {
        "sendPhoto", "sendVideo", "sendDocument", "sendAudio",
        "sendVoice", "sendAnimation",
    }

    last_err = None
    for method, field in chains.get(kind, [("sendDocument", "document")]):
        payload = {"chat_id": chat_id}
        if caption and method in supports_caption:
            if caption_entities:
                payload["caption"] = entities_to_html(caption, caption_entities)
                payload["parse_mode"] = "HTML"
            else:
                payload["caption"] = caption
        files = {field: (name, data, mime)}
        try:
            try:
                res = vibe(method, payload, files=files)
            except ApiError as e:
                if "parse_mode" in payload and e.is_parse_error:
                    log.warning("خطای parse در caption — ارسال بدون قالب‌بندی")
                    payload.pop("parse_mode", None)
                    payload["caption"] = caption
                    res = vibe(method, payload, files=files)
                else:
                    raise
            time.sleep(CFG["send_delay"])
            return res
        except ApiError as e:
            if e.is_fatal_config:
                raise
            last_err = e
            log.warning("%s ناموفق (%s) → تلاش بعدی", method, e.description)

    # هیچ روشی جواب نداد → متن + لینک
    log.warning("ارسال رسانه شکست خورد (%s) → ارسال متن", last_err)
    return send_fallback_text(post, caption, name=name,
                              size=media.get("file_size"))


def send_poll(chat_id, post):
    p = post.get("poll") or {}
    payload = {
        "chat_id": chat_id,
        "question": p.get("question") or "نظرسنجی",
        "options": [o.get("text", "") for o in (p.get("options") or [])][:10],
        "is_anonymous": bool(p.get("is_anonymous", True)),
        "allows_multiple_answers": bool(p.get("allows_multiple_answers", False)),
    }
    try:
        res = vibe("sendPoll", payload)
        time.sleep(CFG["send_delay"])
        return res
    except ApiError as e:
        if e.is_fatal_config:
            raise
        log.warning("sendPoll ناموفق (%s) → ارسال متن", e.description)
        text = payload["question"] + "\n" + "\n".join(
            f"• {o}" for o in payload["options"])
        return send_text_block(chat_id, text)


# ---------------------------------------------------------------------------
# فوروارد یک پست
# ---------------------------------------------------------------------------

def forward(post):
    """فوروارد پست از تلگرام به وایب؛ خروجی: message_id پیام وایب یا None."""
    chat_id = CFG["vibe_channel"]

    if "photo" in post:
        media = max(post["photo"], key=lambda s: s.get("file_size") or 0)
        return send_media(chat_id, media, post.get("caption"),
                          post.get("caption_entities"), post, "photo")
    if "video" in post:
        return send_media(chat_id, post["video"], post.get("caption"),
                          post.get("caption_entities"), post, "video")
    if "animation" in post:
        return send_media(chat_id, post["animation"], post.get("caption"),
                          post.get("caption_entities"), post, "animation")
    if "document" in post:
        return send_media(chat_id, post["document"], post.get("caption"),
                          post.get("caption_entities"), post, "document")
    if "audio" in post:
        return send_media(chat_id, post["audio"], post.get("caption"),
                          post.get("caption_entities"), post, "audio")
    if "voice" in post:
        return send_media(chat_id, post["voice"], post.get("caption"),
                          post.get("caption_entities"), post, "voice")
    if "video_note" in post:
        return send_media(chat_id, post["video_note"], None, None, post, "video_note")
    if "sticker" in post:
        return send_media(chat_id, post["sticker"], None, None, post, "sticker")
    if "poll" in post:
        return send_poll(chat_id, post)
    if "text" in post:
        return send_text_block(chat_id, post["text"], post.get("entities"))

    # موقعیت/مکان/تماس/تاس → متن ساده (sendLocation در وایب کار نمی‌کند)
    if "location" in post:
        loc = post["location"]
        lat, lon = loc.get("latitude"), loc.get("longitude")
        return send_text_block(
            chat_id, f"📍 موقعیت مکانی\nhttps://maps.google.com/?q={lat},{lon}")
    if "venue" in post:
        v = post["venue"]
        loc = v.get("location") or {}
        return send_text_block(
            chat_id,
            f"📍 {v.get('title', '')}\n{v.get('address', '')}\n"
            f"https://maps.google.com/?q={loc.get('latitude')},{loc.get('longitude')}")
    if "contact" in post:
        c = post["contact"]
        return send_text_block(
            chat_id, f"👤 {c.get('first_name', '')} {c.get('last_name', '')}\n"
                     f"📞 {c.get('phone_number', '')}")
    if "dice" in post:
        return send_text_block(chat_id, f"🎲 {post['dice'].get('value', '')}")

    kinds = [k for k in post.keys()
             if k not in ("message_id", "chat", "date", "edit_date",
                          "author_signature", "media_group_id")]
    log.info("نوع پست پشتیبانی نمی‌شود (%s) — رد شد", ", ".join(kinds) or "خالی")
    return None


def handle_edit(post, state):
    """ویرایش پست در تلگرام → ویرایش پیام معادل در وایب (در صورت وجود مپ)."""
    vid = state["map"].get(str(post.get("message_id")))
    if vid is None:
        log.debug("ویرایش بدون مپ (وضعیت پاک شده؟) — نادیده گرفته شد")
        return
    chat_id = CFG["vibe_channel"]
    extra = {"message_id": vid}
    try:
        if "text" in post:
            send_text_block(chat_id, post["text"], post.get("entities"),
                            extra=extra, method="editMessageText")
        elif "caption" in post:
            try:
                send_text_block(chat_id, post["caption"], post.get("caption_entities"),
                                key="caption", extra=extra,
                                method="editMessageCaption")
            except ApiError as e:
                if e.is_fatal_config:
                    raise
                log.warning("editMessageCaption پشتیبانی نمی‌شود — نادیده گرفته شد")
        else:
            log.debug("نوع ویرایش پشتیبانی نمی‌شود — نادیده گرفته شد")
    except ApiError as e:
        if e.is_fatal_config:
            raise
        log.warning("ویرایش ارسال نشد: %s", e.description)


# ---------------------------------------------------------------------------
# وضعیت (offset + مپ پیام‌ها)
# ---------------------------------------------------------------------------

def load_state() -> dict:
    p = CFG["state_file"]
    state = {}
    if p.is_file():
        try:
            state = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            log.warning("state.json خراب بود → شروع تازه")
    state.setdefault("offset", None)
    state.setdefault("map", {})
    return state


def save_state(state: dict) -> None:
    if len(state["map"]) > MAX_MAP_ENTRIES:
        for k in list(state["map"])[: MAX_MAP_ENTRIES // 2]:
            del state["map"][k]
    p = CFG["state_file"]
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


# ---------------------------------------------------------------------------
# بررسی‌های اولیه
# ---------------------------------------------------------------------------

def startup_checks(skip=False):
    me_tg = tg("getMe", max_attempts=2)
    log.info("ربات تلگرام: @%s", me_tg.get("username"))
    me_v = vibe("getMe", max_attempts=2)
    log.info("ربات وایب: @%s", me_v.get("username"))

    # اگر وبهوکی قبلاً تنظیم شده باشد getUpdates کار نمی‌کند
    try:
        tg("deleteWebhook", {"drop_pending_updates": False}, max_attempts=1)
    except ApiError:
        pass

    if skip:
        return me_tg

    # کانال مبدأ (تلگرام) — ربات حتماً باید ادمین باشد
    try:
        ch = tg("getChat", {"chat_id": CFG["tg_channel"]})
        log.info("کانال مبدأ: %s (id=%s)",
                 ch.get("title") or ch.get("username"), ch.get("id"))
        member = tg("getChatMember",
                    {"chat_id": CFG["tg_channel"], "user_id": me_tg["id"]})
        if member.get("status") not in ("administrator", "creator"):
            log.error("❌ ربات تلگرام ادمین کانال مبدأ نیست (وضعیت: %s)؛ "
                      "پست‌ها هرگز دریافت نمی‌شوند!", member.get("status"))
            log.error("   ربات @%s را به‌عنوان مدیر به کانال اضافه کنید.",
                      me_tg.get("username"))
            sys.exit(1)
        log.info("✅ ربات تلگرام ادمین کانال مبدأ است")
        gh_notice(f"تلگرام: کانال id={ch.get('id')} (@{ch.get('username')}) ربات ادمین ✓")
    except ApiError as e:
        log.error("❌ دسترسی به کانال مبدأ ممکن نشد: %s", e.description)
        log.error("   آیدی TG_CHANNEL و ادمین بودن ربات را بررسی کنید.")
        sys.exit(1)

    # کانال مقصد (وایب) — فقط هشدار (رفتار سرور وایب ممکن است متفاوت باشد)
    try:
        vch = vibe("getChat", {"chat_id": CFG["vibe_channel"]}, max_attempts=2)
        log.info("کانال مقصد: %s (id=%s)",
                 vch.get("title") or vch.get("username"), vch.get("id"))
        gh_notice(f"وایب getChat: id={vch.get('id')} title={vch.get('title')} "
                  f"username={vch.get('username')}")
    except ApiError as e:
        log.warning("⚠️ کانال مقصد وایب قابل استعلام نیست: %s — اگر آیدی "
                    "اشتباه باشد پیام‌ها ارسال نمی‌شوند", e.description)
        gh_error(f"وایب getChat ناموفق: {e.description}")
    try:
        vm = vibe("getChatMember",
                  {"chat_id": CFG["vibe_channel"], "user_id": me_v["id"]},
                  max_attempts=1)
        if vm.get("status") in ("administrator", "creator"):
            log.info("✅ ربات وایب ادمین کانال مقصد است")
            gh_notice(f"وایب ادمین: {vm.get('status')} ✓")
        else:
            log.warning("⚠️ ربات وایب ادمین کانال مقصد نیست (وضعیت: %s)",
                        vm.get("status"))
            gh_error(f"وایب ادمین نیست: {vm.get('status')}")
    except ApiError as e:
        log.warning("⚠️ وضعیت ادمین ربات وایب بررسی نشد: %s", e.description)
    return me_tg


# ---------------------------------------------------------------------------
# حلقه اصلی
# ---------------------------------------------------------------------------

def process_update(upd, state):
    uid = upd.get("update_id")
    post = upd.get("channel_post")
    edited = upd.get("edited_channel_post")
    try:
        if post is not None or edited is not None:
            p = post if post is not None else edited
            if matches_channel(p.get("chat") or {}, CFG["tg_channel"]):
                if post is not None:
                    res = forward(p)
                    vid = res.get("message_id") if isinstance(res, dict) else res
                    if vid:
                        state["map"][str(p.get("message_id"))] = vid
                        log.info("✅ پست #%s → پیام وایب #%s",
                                 p.get("message_id"), vid)
                        gh_notice(f"ارسال شد: TG#{p.get('message_id')} → وایب#{vid}")
                else:
                    handle_edit(p, state)
            else:
                log.debug("پست از کانال پیکربندی‌شده نیست — نادیده گرفته شد")
        else:
            log.debug("نوع آپدیت دیگر — نادیده گرفته شد")
    except ApiError as e:
        if e.is_fatal_config:
            log.error("❌ خطای کشنده: %s", e.description)
            log.error("   توکن، آیدی کانال و حق ادمین ربات‌ها را بررسی کنید.")
            gh_error(f"خطای کشنده: {e.description}")
            save_state(state)
            sys.exit(1)
        log.error("❌ شکست در پردازش پست: %s", e.description)
        gh_error(f"ارسال پست ناموفق: {e.description}")
        if uid is not None:
            state["offset"] = uid + 1
            save_state(state)
        return False
    if uid is not None:
        state["offset"] = uid + 1
        save_state(state)
    return True


def prepare_offset(state):
    """در اولین اجرا تصمیم بگیر: از همین حالا یا از پست‌های ذخیره‌شده (۲۴ ساعت)."""
    if state.get("offset"):
        return
    if CFG["start_mode"] == "latest":
        batch = get_updates(offset=-1, timeout=0)
        if batch:
            state["offset"] = batch[-1]["update_id"] + 1
            save_state(state)
            log.info("حالت latest: %d پست قبلی نادیده گرفته شد", len(batch))
        else:
            log.info("حالت latest: پست قبلی در انتظار نیست")
    else:
        log.info("حالت history: پست‌های ذخیره‌شده (حداکثر ۲۴ ساعت) فوروارد می‌شوند")


def run(once=False):
    state = load_state()
    prepare_offset(state)

    if once:
        batch = get_updates(state.get("offset"), timeout=0)
        gh_notice(f"پست‌های در انتظار: {len(batch)}")
        ok_n = fail_n = 0
        for upd in batch:
            if process_update(upd, state):
                ok_n += 1
                # تأیید سمت سرور بلافاصله بعد از هر پست موفق تا چیزی گم نشود
                if state.get("offset") is not None:
                    get_updates(state["offset"], timeout=0, max_attempts=2)
            else:
                fail_n += 1
                break
        gh_notice(f"نتیجه: دریافت {len(batch)}، ارسال {ok_n}، ناموفق {fail_n}")
        log.info("--once تمام شد (%d آپدیت: %d موفق، %d ناموفق)",
                 len(batch), ok_n, fail_n)
        return

    log.info("شروع شنود long-poll (هر %s ثانیه) — با Ctrl+C متوقف کنید",
             CFG["poll_timeout"])
    while True:
        try:
            batch = get_updates(state.get("offset"))
        except ApiError as e:
            if e.is_fatal_config:
                log.error("❌ %s", e.description)
                sys.exit(1)
            log.warning("خطا در دریافت آپدیت: %s — ۱۰ ثانیه دیگر دوباره",
                        e.description)
            time.sleep(10)
            continue
        if not batch:
            continue
        for upd in batch:
            process_update(upd, state)


def run_diag():
    'تشخیص: وضعیت دو سمت + کاوش شناسه عددی کانال وایب.'
    # تلگرام: همه آپدیت‌ها بدون فیلتر (آیا پیام خصوصی به ربات رسیده؟)
    try:
        raw = tg("getUpdates", {"timeout": 0}, max_attempts=1) or []
        gh_notice(f"DIAG تلگرام getUpdates بدون فیلتر: {len(raw)} آپدیت")
        for i, u in enumerate(raw[:6]):
            kinds = ",".join(u.keys())
            chat = None
            for v in u.values():
                if isinstance(v, dict) and isinstance(v.get("chat"), dict):
                    chat = v["chat"]
                    break
            gh_notice(f"DIAG تلگرام آپدیت#{i} kind=[{kinds}] chat_id="
                      f"{chat.get('id') if chat else None} "
                      f"username={chat.get('username') if chat else None}")
    except ApiError as e:
        gh_error(f"DIAG تلگرام getUpdates FAIL: {e.description}")

    # وایب: وضعیت وب‌هوک
    try:
        wh = vibe("getWebhookInfo", {}, max_attempts=1)
        gh_notice(f"DIAG وایب webhook: url={wh.get('url') or '(خالی)'} "
                  f"pending={wh.get('pending_update_count')}")
        if wh.get("url"):
            vibe("deleteWebhook", {}, max_attempts=1)
            gh_notice("DIAG وایب: وب‌هوک قبلی پاک شد")
    except ApiError as e:
        gh_error(f"DIAG وایب getWebhookInfo FAIL: {e.description}")

    # وایب: آیا روش resolve کردن یوزرنیم وجود دارد؟
    try:
        r = vibe("resolveUsername", {"username": "car_stars_7"}, max_attempts=1)
        gh_notice(f"DIAG وایب resolveUsername: {repr(r)[:300]}")
    except ApiError as e:
        gh_notice(f"DIAG وایب resolveUsername: {e.description}")

    # وایب: چند نوبت getUpdates تا آپدیت‌های تازه پیدا شوند
    ups = []
    attempts = (
        ("limit=100 offset=0", {"limit": 100, "offset": 0}),
        ("limit=100 timeout=0", {"limit": 100, "timeout": 0}),
        ("limit=100 longpoll30", {"limit": 100, "timeout": 30, "offset": 0}),
        ("limit+allowed25", {"limit": 100, "timeout": 25, "offset": 0,
                             "allowed_updates": ["message", "channel_post",
                                                 "edited_channel_post",
                                                 "edited_message"]}),
    )
    for label, params in attempts:
        if ups:
            break
        try:
            res = vibe("getUpdates", params, max_attempts=1) or []
            gh_notice(f"DIAG وایب getUpdates [{label}]: {len(res)} آپدیت")
            if res:
                ups = res
        except ApiError as e:
            gh_error(f"DIAG وایب getUpdates [{label}] FAIL: {e.description}")

    if not ups:
        try:
            r = requests.get(f"{CFG['vibe_base']}/bot{CFG['vibe_token']}/getUpdates",
                             params={"limit": 100, "offset": 0, "timeout": 0},
                             timeout=(15, 30))
            gh_notice(f"DIAG وایب GET limit=100: http={r.status_code} "
                      f"body={r.text[:400]}")
            body = r.json()
            if isinstance(body, dict) and body.get("ok") and body.get("result"):
                ups = body["result"]
                gh_notice(f"DIAG وایب GET: {len(ups)} آپدیت پیدا شد")
        except (requests.RequestException, ValueError) as e:
            gh_error(f"DIAG وایب GET FAIL: {e}")

    # گزارش هر آپدیت و جمع‌آوری چت‌های کشف‌شده
    found: dict = {}
    for i, u in enumerate(ups[:15]):
        kinds = ",".join(u.keys())
        chat = None
        fwd = None
        txt = ""
        for v in u.values():
            if not isinstance(v, dict):
                continue
            if chat is None and isinstance(v.get("chat"), dict):
                chat = v["chat"]
            if fwd is None and isinstance(v.get("forward_from_chat"), dict):
                fwd = v["forward_from_chat"]
            if not txt and isinstance(v.get("text"), str):
                txt = v["text"][:60]
        if fwd and fwd.get("id") is not None:
            found[fwd["id"]] = fwd
            gh_notice(f"DIAG forward_from_chat: id={fwd.get('id')} "
                      f"type={fwd.get('type')} title={fwd.get('title')}")
        if chat and chat.get("id") is not None:
            found[chat["id"]] = chat
            gh_notice(f"DIAG آپدیت#{i} kind=[{kinds}] chat_id={chat.get('id')} "
                      f"type={chat.get('type')} title={chat.get('title')} "
                      f"username={chat.get('username')} text={txt}")
        else:
            gh_notice(f"DIAG آپدیت#{i} kind=[{kinds}] بدون chat text={txt}")
    if not ups:
        gh_error("DIAG وایب: هیچ آپدیتی دریافت نشد — ربات پیامی ندیده")

    me_id = None
    try:
        me = vibe("getMe", {}, max_attempts=1)
        me_id = me.get("id")
        gh_notice(f"DIAG وایب getMe: id={me_id} username={me.get('username')}")
    except ApiError as e:
        gh_error(f"DIAG وایب getMe FAIL: {e.description}")

    # کاوش MTProto با کتابخانه vibegram: شناسه عددی کانال وایب را پیدا می‌کند
    # (getUpdates وایب همیشه خالی است؛ راه دریافت از سمت MTProto/WebSocket)
    try:
        import asyncio as _aio
        try:
            from botapi import VibeBot as _VibeBot
        except ImportError:  # ساختار بسته‌بندی پای‌پی
            from vibegram.botapi import VibeBot as _VibeBot

        async def _mtprobe():
            lines, forms = [], []
            bot = _VibeBot(token=CFG["vibe_token"])
            async with bot:  # connect + ورود با توکن ربات
                me = await bot.get_me()
                lines.append(f"login OK id={me.id} "
                             f"username={getattr(me, 'username', None)}")
                try:
                    ent = await bot.resolve_username("car_stars_7")
                    lines.append(f"resolve @car_stars_7 → {type(ent).__name__} "
                                 f"id={ent.id} title={getattr(ent, 'title', None)}")
                    forms.append(str(ent.id))
                    try:
                        marked = await bot.get_peer_id(ent)
                        if str(marked) not in forms:
                            forms.append(str(marked))
                        lines.append(f"marked id={marked}")
                    except Exception as e:
                        lines.append(f"marked FAIL {type(e).__name__}: {e}")
                except Exception as e:
                    lines.append(f"resolve FAIL {type(e).__name__}: {e}")
                try:
                    dl = []
                    async for d in bot.iter_dialogs(limit=20):
                        nm = (getattr(d, "title", None)
                              or getattr(d, "name", None) or "?")
                        dl.append(f"{d.id}:{nm}")
                        ent2 = getattr(d, "entity", None)
                        un = (getattr(ent2, "username", None) or "").lower()
                        if un == "car_stars_7" or str(nm).lower() == "car_stars_7":
                            if str(d.id) not in forms:
                                forms.append(str(d.id))
                    lines.append("dialogs: " + (" | ".join(dl) if dl else "none"))
                except Exception as e:
                    lines.append(f"dialogs FAIL {type(e).__name__}: {e}")
            return lines, forms

        mt_lines, mt_forms = _aio.run(_aio.wait_for(_mtprobe(), 100))
        for _l in mt_lines:
            gh_notice(f"DIAG MTProto {_l}")
        for _cid in mt_forms:
            _key = int(_cid) if _cid.lstrip("-").isdigit() else _cid
            found[_key] = {"id": _key, "type": "channel",
                           "title": "car_stars_7 (MTProto)"}
            gh_notice(f"DIAG MTProto نامزد کانال وایب: {_cid}")
    except Exception as e:
        gh_error(f"DIAG MTProto probe FAIL: {type(e).__name__}: {e}")

    if not found:
        gh_error("DIAG هیچ چتی کشف نشد")
        sys.exit(1)

    # ارسال پیام تستی به هر چت کشف‌شده (به‌جز خود ربات)
    for cid, chat in list(found.items())[:6]:
        if cid == me_id:
            continue
        try:
            info = vibe("getChat", {"chat_id": cid}, max_attempts=1)
            gh_notice(f"DIAG getChat [{cid}]: type={info.get('type')} "
                      f"title={info.get('title')} username={info.get('username')}")
        except ApiError as e:
            gh_notice(f"DIAG getChat [{cid}] FAIL: {e.description}")
        try:
            res = vibe("sendMessage", {
                "chat_id": cid,
                "text": "🧪 پیام تست TGtoVB — اگر اینجا می‌بینید، مسیر ارسال "
                        "به وایب سالم است.",
            }, max_attempts=1)
            vid = res.get("message_id") if isinstance(res, dict) else res
            gh_notice(f"DIAG sendMessage OK → chat_id={cid} msg#{vid}")
            if str(chat.get("type", "")).startswith("channel"):
                CFG["vibe_channel"] = str(cid)
                gh_notice(f"DIAG کانال مقصد = {cid} تنظیم شد")
        except ApiError as e:
            gh_error(f"DIAG sendMessage FAIL → chat_id={cid}: {e.description}")


def main():
    parser = argparse.ArgumentParser(
        description="فوروارد پست‌های کانال تلگرام به کانال وایب (رایگان)")
    parser.add_argument("--once", action="store_true",
                        help="یک نوبت دریافت و فوروارد، سپس خروج (مناسب cron)")
    parser.add_argument("--check", action="store_true",
                        help="فقط بررسی توکن‌ها و دسترسی‌ها؛ بدون فوروارد")
    parser.add_argument("--skip-checks", action="store_true",
                        help="پرش از بررسی ادمین در شروع اجرا")
    parser.add_argument("--diag", action="store_true",
                        help="تشخیص: گزارش پست‌های در انتظار + پیام تستی به وایب")
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    configure()
    startup_checks(skip=args.skip_checks)
    if args.check:
        log.info("✅ همه بررسی‌ها انجام شد — مشکلی نیست")
        return
    if args.diag:
        run_diag()
        run(once=True)
        return
    try:
        run(once=args.once)
    except KeyboardInterrupt:
        log.info("متوقف شد ✓")


if __name__ == "__main__":
    main()
