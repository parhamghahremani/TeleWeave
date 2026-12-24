"""
Userbot/modules/packages/auto_forwarder/content.py
═════════════════════════════════════════════════════════════════
What kind of content a message carries, and the module's defaults.

Two things live here:

- the content classification (txt / link / pic / vid / file) — the
  shared media predicates decide it, so it always agrees with
  ``classify_message()``
- the default settings dict and the tunables (album size, grouping
  delay)

Pure functions and data — no state, no client.
═════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from telethon.tl.types import (
    DocumentAttributeAnimated,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    MessageMediaWebPage,
)

from Userbot.helpers.utils import classify_message, is_audio, is_file, is_photo

# ── تنظیمات پیش‌فرض ───────────────────────────────────────────────────────────

_DEFAULT: dict[str, bool] = {
    "txt":     False,  # پیام‌های متنی محض
    "link":    False,  # پیام‌های لینک (WebPage preview)
    "pic":     False,  # عکس
    "vid":     False,  # ویدیو / گیف
    "file":    False,  # فایل
    "caption": False,  # caption پیام اصلی
}

#: The content types `autofor all` toggles. `caption` is deliberately not
#: one of them — it is a modifier (send the original caption too), not a
#: content type, and `all` never touches it.
#:
#: v3.2.2 (B-12): "link" was added. It was missing entirely, so a link
#: message (WebPage preview) was never forwarded even with `autofor all`
#: on — while `all` advertises itself as covering every type.
_ALL_CONTENT_TYPES: tuple[str, ...] = ("txt", "link", "pic", "vid", "file")

#: حداکثر آیتم در هر album (محدودیت تلگرام)
_ALBUM_MAX   = 10
#: تأخیر گروه‌بندی: اگه ظرف این مدت پیام جدید نرسه، flush می‌شه
_GROUP_DELAY = 1.0


# ── تشخیص نوع محتوا ──────────────────────────────────────────────────────────

def _content_type(msg) -> str | None:
    """
    نوع محتوای پیام را برمی‌گرداند.

    برگشتی: 'txt' | 'link' | 'pic' | 'vid' | 'file' | None
    None یعنی نباید فوروارد بشه (sticker، پیام خالی یا نوع پشتیبانی‌نشده)

    Text without media, or with a WebPage preview, is `link` or `txt` as
    decided by classify_message().
    """
    if msg.media is None or isinstance(msg.media, MessageMediaWebPage):
        if not msg.message:
            return None
        return "link" if classify_message(msg) == "link" else "txt"

    document = getattr(msg.media, "document", None)
    attributes = document.attributes if document else []
    # Checked first: a video sticker also carries a video attribute.
    if any(isinstance(a, DocumentAttributeSticker) for a in attributes):
        return None
    if is_photo(msg.media):
        return "pic"
    if any(isinstance(a, DocumentAttributeVideo) for a in attributes):
        return "vid"
    if is_audio(msg.media) or is_file(msg.media):
        return "file"
    return None


# ── گروه‌بندی album ─────────────────────────────────────────────────────────

def _album_kind(media) -> str | None:
    """
    Which album *media* may join: "visual" (photo/video), "document", or
    None for items sent on their own (audio, voice, GIF, round video).
    """
    document = getattr(media, "document", None)
    attributes = document.attributes if document else []
    if is_audio(media) or any(
        isinstance(a, DocumentAttributeAnimated)
        or (isinstance(a, DocumentAttributeVideo) and a.round_message)
        for a in attributes
    ):
        return None
    if is_photo(media) or any(isinstance(a, DocumentAttributeVideo) for a in attributes):
        return "visual"
    return "document"


def _fingerprint(media) -> tuple:
    """Identify a photo or document across messages."""
    item = getattr(media, "document", None) or getattr(media, "photo", None)
    return ("media", getattr(item, "id", id(media)))
