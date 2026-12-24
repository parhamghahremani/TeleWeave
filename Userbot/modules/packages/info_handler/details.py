"""
Userbot/modules/packages/info_handler/details.py
═════════════════════════════════════════════════════════════════
The type-specific section of the report: file, video, photo, link and
"other". Pure functions over a message; no client, no I/O.
═════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from telethon.helpers import add_surrogate, del_surrogate
from telethon.tl.types import (
    DocumentAttributeAnimated,
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeImageSize,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    Message,
    MessageEntityTextUrl,
    MessageEntityUrl,
    MessageMediaContact,
    MessageMediaDice,
    MessageMediaDocument,
    MessageMediaGame,
    MessageMediaGeo,
    MessageMediaGeoLive,
    MessageMediaInvoice,
    MessageMediaPhoto,
    MessageMediaPoll,
    MessageMediaVenue,
    MessageMediaWebPage,
    ReplyInlineMarkup,
    WebPage,
    WebPageEmpty,
    WebPagePending,
)

from Userbot.helpers.utils import get_file_extension, get_file_size, get_inline_button_url
from Userbot.modules.packages.info_handler.formatting import code, field

#: How many links / buttons are listed before "and N more".
_LIST_LIMIT = 5


def _document(media):
    return media.document if isinstance(media, MessageMediaDocument) else None


def _file_name(document) -> str | None:
    return next(
        (a.file_name for a in document.attributes if isinstance(a, DocumentAttributeFilename)),
        None,
    )


def _file(msg: Message) -> list[str]:
    document = _document(msg.media)
    if document is None:
        return []
    lines = [
        "<b>📎 جزئیات فایل:</b>",
        field("File ID", document.id),
        field("حجم", get_file_size(document.size)),
    ]
    if ext := get_file_extension(msg.media):
        lines.append(field("فرمت", ext))
    if document.mime_type:
        lines.append(field("MIME", document.mime_type))
    if name := _file_name(document):
        lines.append(field("نام فایل", name))
    if any(isinstance(a, DocumentAttributeAnimated) for a in document.attributes):
        lines.append("• نوع: <b>GIF (Animated)</b>")
    return lines


def _video(msg: Message) -> list[str]:
    document = _document(msg.media)
    if document is None:
        return []
    lines = [
        "<b>🎬 جزئیات ویدیو:</b>",
        field("Video ID", document.id),
        field("حجم", get_file_size(document.size)),
    ]
    if document.mime_type:
        lines.append(field("MIME", document.mime_type))
    for attr in document.attributes:
        if isinstance(attr, DocumentAttributeVideo):
            lines.append(field("مدت", f"{attr.duration}s"))
            lines.append(field("ابعاد", f"{attr.w}×{attr.h}"))
            if attr.supports_streaming:
                lines.append("• Streaming: ✅")
            if attr.round_message:
                lines.append("• نوع: <b>Video Note (دایره‌ای)</b>")
    if name := _file_name(document):
        lines.append(field("نام", name))
    return lines


def _size_in_bytes(size) -> int | None:
    """Byte size of one PhotoSize variant."""
    if progressive := getattr(size, "sizes", None):
        return max(progressive)
    if (plain := getattr(size, "size", None)) is not None:
        return plain
    data = getattr(size, "bytes", None)
    return len(data) if data is not None else None


def _photo(msg: Message) -> list[str]:
    media = msg.media
    if isinstance(media, MessageMediaPhoto) and media.photo:
        lines = ["<b>🖼 جزئیات عکس:</b>", field("Photo ID", media.photo.id)]
        sized = [s for s in getattr(media.photo, "sizes", None) or () if hasattr(s, "w")]
        if sized:
            largest = max(sized, key=lambda s: s.w * s.h)
            lines.append(field("ابعاد", f"{largest.w}×{largest.h}"))
            if (size := _size_in_bytes(largest)) is not None:
                lines.append(field("حجم", get_file_size(size)))
        return lines

    document = _document(media)
    if document is None:
        return []
    lines = [
        "<b>🖼 جزئیات عکس (فایل سند):</b>",
        field("File ID", document.id),
        field("حجم", get_file_size(document.size)),
    ]
    if document.mime_type:
        lines.append(field("MIME", document.mime_type))
    if name := _file_name(document):
        lines.append(field("نام فایل", name))
    if ext := get_file_extension(media):
        lines.append(field("فرمت", ext))
    for attr in document.attributes:
        if isinstance(attr, DocumentAttributeImageSize):
            lines.append(field("ابعاد", f"{attr.w}×{attr.h}"))
    return lines


def _more(total: int, noun: str) -> list[str]:
    return [f"  … و {code(total - _LIST_LIMIT)} {noun} دیگر"] if total > _LIST_LIMIT else []


def _link(msg: Message) -> list[str]:
    lines = ["<b>🔗 جزئیات لینک:</b>"]
    media = msg.media

    if isinstance(media, MessageMediaWebPage) and media.webpage:
        page = media.webpage
        if isinstance(page, WebPage):
            lines.append("• نوع: <b>WebPage Preview</b>")
            for label, value, limit in (
                ("URL", page.url, 200),
                ("Site", page.site_name, 100),
                ("Title", page.title, 100),
                ("Description", page.description, 150),
                ("Duration", f"{page.duration}s" if page.duration else None, 20),
                ("Author", page.author, 100),
            ):
                if value:
                    lines.append(field(label, value, limit))
        elif isinstance(page, WebPagePending):
            lines.append("• نوع: <b>WebPage Pending</b> (در حال تولید preview)")
        elif isinstance(page, WebPageEmpty):
            lines.append("• نوع: <b>WebPage Empty</b>")

    links = [e for e in msg.entities or () if isinstance(e, (MessageEntityUrl, MessageEntityTextUrl))]
    if links:
        lines.append(field("تعداد URL entities", len(links)))
        # Entity offsets count UTF-16 units of the RAW text (msg.message),
        # not of msg.text, which has markdown markers added.
        raw = add_surrogate(msg.message or "")
        for entity in links[:_LIST_LIMIT]:
            shown = del_surrogate(raw[entity.offset:entity.offset + entity.length])
            target = entity.url if isinstance(entity, MessageEntityTextUrl) else None
            arrow = f" → {code(target)}" if target else ""
            lines.append(f"  - {code(shown, 60 if target else 200)}{arrow}")
        lines.extend(_more(len(links), "لینک"))

    markup = msg.reply_markup
    if isinstance(markup, ReplyInlineMarkup):
        buttons = [
            (getattr(button, "text", "") or "?", url)
            for row in markup.rows
            for button in row.buttons
            if (url := get_inline_button_url(button))
        ]
        if buttons:
            lines.append(f"• 🔘 دکمه‌های لینک (inline keyboard): {code(len(buttons))}")
            for label, url in buttons[:_LIST_LIMIT]:
                lines.append(f"  - {code(label, 40)} → {code(url, 100)}")
            lines.extend(_more(len(buttons), "دکمه"))

    if len(lines) == 1:
        lines.append("• لینک داخل متن ساده (بدون entity)")
    return lines


def _document_other(document) -> list[str]:
    for attr in document.attributes:
        if isinstance(attr, DocumentAttributeSticker):
            lines = ["• نوع: <b>Sticker</b>", field("Emoji", attr.alt)]
            if short_name := getattr(attr.stickerset, "short_name", None):
                lines.append(field("Set", short_name))
            return lines
    for attr in document.attributes:
        if isinstance(attr, DocumentAttributeAudio):
            lines = ["• نوع: <b>Voice Message</b>" if attr.voice else "• نوع: <b>Audio File</b>"]
            if not attr.voice:
                if attr.performer:
                    lines.append(field("Artist", attr.performer, 100))
                if attr.title:
                    lines.append(field("Title", attr.title, 100))
            if attr.duration:
                lines.append(field("Duration", f"{attr.duration}s"))
            return lines
    return [field("MIME", document.mime_type), field("حجم", get_file_size(document.size))]


def _other(msg: Message) -> list[str]:
    media = msg.media
    lines: list[str] = []

    if isinstance(media, MessageMediaContact):
        lines += ["• نوع: <b>Contact</b>", field("Phone", media.phone_number)]
        if name := f"{media.first_name or ''} {media.last_name or ''}".strip():
            lines.append(field("Name", name))
    elif isinstance(media, (MessageMediaGeo, MessageMediaGeoLive)):
        live = isinstance(media, MessageMediaGeoLive)
        lines.append("• نوع: <b>Live Location</b>" if live else "• نوع: <b>Location</b>")
        if hasattr(media.geo, "lat"):
            lines += [field("Lat", media.geo.lat), field("Long", media.geo.long)]
        if live and media.period:
            lines.append(field("Period", f"{media.period}s"))
    elif isinstance(media, MessageMediaVenue):
        lines.append("• نوع: <b>Venue</b>")
        if media.title:
            lines.append(field("Title", media.title, 100))
        if media.address:
            lines.append(field("Address", media.address))
    elif isinstance(media, MessageMediaPoll):
        lines.append("• نوع: <b>Poll</b>")
        # A plain str on old API layers, TextWithEntities on new ones.
        question = getattr(media.poll.question, "text", media.poll.question)
        lines.append(field("Question", question, 100))
        voters = getattr(media.results, "total_voters", None)
        if voters is not None:
            lines.append(field("Votes", voters))
    elif isinstance(media, MessageMediaDice):
        lines += ["• نوع: <b>Dice</b>", field("Emoji", media.emoticon), field("Value", media.value)]
    elif isinstance(media, MessageMediaGame):
        lines += ["• نوع: <b>Game</b>", field("Title", media.game.title, 100)]
    elif isinstance(media, MessageMediaInvoice):
        lines += [
            "• نوع: <b>Invoice</b>",
            field("Title", media.title, 100),
            field("Currency", media.currency),
            # Telegram gives the total in the currency's smallest unit.
            field("Amount (کوچک‌ترین واحد ارز)", media.total_amount),
        ]
    elif document := _document(media):
        lines += _document_other(document)
    elif media is not None:
        lines.append(field("نوع", type(media).__name__.removeprefix("MessageMedia")))

    return ["<b>📦 جزئیات سایر:</b>", *lines] if lines else []


_BUILDERS = {"file": _file, "vid": _video, "pic": _photo, "link": _link, "other": _other}


def type_details(msg: Message, msg_type: str) -> str:
    """The details section for *msg_type*, or "" when there is none."""
    builder = _BUILDERS.get(msg_type)
    return "\n".join(builder(msg)) if builder else ""
