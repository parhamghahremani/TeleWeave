"""
Userbot/modules/packages/whois_handler/builders.py
═════════════════════════════════════════════════════════════════
Builds the report for a user, channel/supergroup or basic group.

Reports are HTML (``parse_mode="html"``). Every value that comes from
Telegram is escaped and length-capped here, so a name or bio can neither
break the formatting nor inject a link, and the report stays well under
the message size limit.
═════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from html import escape

from telethon import TelegramClient
from telethon.extensions import html, markdown
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.messages import GetFullChatRequest
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.types import Channel, Chat, User

from Userbot.helpers.utils import FLOOD_ERRORS, format_user_flags, format_user_status, truncate

_DATE_FORMAT = "%Y-%m-%d %H:%M:%S UTC"


def text(value, limit: int = 200) -> str:
    """Escaped, capped, single-line plain text."""
    return escape(truncate(" ".join(str(value).split()), limit), quote=False)


def code(value, limit: int = 200) -> str:
    return f"<code>{text(value, limit)}</code>"


def from_markdown(value: str) -> str:
    """Convert the project's OWN markdown strings (never user content)."""
    return html.unparse(*markdown.parse(value))


def _field(label: str, value, limit: int = 200) -> str:
    return f"• <b>{label}:</b> {code(value, limit)}"


def _username_lines(username: str | None) -> list[str]:
    if not username:
        return []
    return [
        f"• <b>یوزرنیم:</b> @{text(username)}",
        f"• <b>لینک:</b> t.me/{text(username)}",
    ]


def _restriction_lines(entity) -> list[str]:
    reasons = getattr(entity, "restriction_reason", None)
    if not reasons:
        return []
    parts = []
    for reason in reasons:
        platform = getattr(reason, "platform", None) or "?"
        detail = getattr(reason, "reason", None)
        parts.append(f"{platform}: {detail}" if detail else platform)
    return [_field("محدودیت", " | ".join(parts), 300)]


def _date_lines(entity) -> list[str]:
    date = getattr(entity, "date", None)
    return [_field("تاریخ ساخت", date.strftime(_DATE_FORMAT))] if date else []


def _dc_lines(entity) -> list[str]:
    dc_id = getattr(getattr(entity, "photo", None), "dc_id", None)
    return [_field("DC ID", dc_id)] if dc_id else []


def _invite_lines(full) -> list[str]:
    link = getattr(getattr(full, "exported_invite", None), "link", None)
    return [_field("لینک دعوت", link)] if link else []


def _flag_lines(entity, flags: tuple[tuple[str, str], ...]) -> list[str]:
    active = [label for attribute, label in flags if getattr(entity, attribute, False)]
    return [f"• <b>وضعیت:</b> {', '.join(active)}"] if active else []


async def _full(client: TelegramClient, request, log):
    """Run a GetFull* request; None when the details are unavailable."""
    try:
        return await client(request)
    except FLOOD_ERRORS:
        raise
    except Exception as exc:
        log("%s failed: %s", type(request).__name__, exc)
        return None


async def build_user(client: TelegramClient, user: User, photo_count: int | None, log) -> str:
    name = " ".join(p for p in (user.first_name, user.last_name) if p) or "Unknown"
    lines = ["👤 <b>اطلاعات کاربر</b>\n", _field("نام", name)]
    lines += _username_lines(user.username)
    lines.append(_field("ID", user.id))
    if user.phone:
        lines.append(_field("شماره", user.phone))
    flags = format_user_flags(user, include_self=True)
    lines.append(f"• <b>وضعیت:</b> {', '.join(flags) if flags else 'کاربر عادی'}")
    if user.lang_code:
        lines.append(_field("زبان", user.lang_code))
    lines += _restriction_lines(user)
    if photo_count:
        lines.append(_field("عکس‌های پروفایل", photo_count))
    lines += _dc_lines(user)
    if status := format_user_status(user.status):
        lines.append(from_markdown("\n".join(status)))
    if user.contact:
        lines.append("• <b>مخاطب:</b> ✅ در لیست مخاطبین شما")

    response = await _full(client, GetFullUserRequest(user), log)
    if response is not None:
        full = response.full_user
        if full.about:
            lines.append(_field("بیو", full.about))
        if full.common_chats_count:
            lines.append(_field("چت‌های مشترک", full.common_chats_count))
    return "\n".join(lines)


def _linked_chat_lines(response) -> list[str]:
    """The discussion chat, taken from the chats the same response carries."""
    linked_id = response.full_chat.linked_chat_id
    if not linked_id:
        return []
    linked = next((c for c in response.chats if c.id == linked_id), None)
    if linked is None:
        return [_field("چت مرتبط ID", linked_id)]
    title = getattr(linked, "title", None) or str(linked_id)
    if username := getattr(linked, "username", None):
        return [f"• <b>چت مرتبط:</b> @{text(username)} ({text(title)})"]
    return [f"• <b>چت مرتبط:</b> {code(title)} (ID: {code(linked_id)})"]


async def build_channel(client: TelegramClient, channel: Channel, log) -> str:
    if channel.broadcast:
        heading = "📢 <b>اطلاعات کانال</b>\n"
    elif channel.megagroup:
        heading = "👥 <b>اطلاعات سوپرگروه</b>\n"
    else:
        heading = "📢 <b>اطلاعات چت</b>\n"
    lines = [heading, _field("عنوان", channel.title or "Unknown")]
    lines += _username_lines(channel.username)
    lines.append(_field("ID", f"-100{channel.id}"))
    lines += _flag_lines(channel, (
        ("verified", "✅ Verified"),
        ("scam", "⚠️ Scam"),
        ("fake", "⚠️ Fake"),
        ("gigagroup", "📢 Broadcast Group"),
        ("noforwards", "🚫 بدون فوروارد"),
        ("creator", "👑 Creator"),
    ))
    lines += _restriction_lines(channel)
    lines += _date_lines(channel)
    lines += _dc_lines(channel)
    for attribute, line in (
        ("slowmode_enabled", "• <b>Slow mode:</b> ✅ فعال"),
        ("join_to_send", "• <b>ارسال پیام فقط برای اعضا:</b> ✅"),
        ("stories_hidden", "• <b>استوری‌ها:</b> 🙈 مخفی"),
    ):
        if getattr(channel, attribute, False):
            lines.append(line)

    response = await _full(client, GetFullChannelRequest(channel), log)
    full = getattr(response, "full_chat", None)
    members = getattr(channel, "participants_count", None) or getattr(full, "participants_count", None)
    if members:
        lines.append(_field("تعداد اعضا", f"{members:,}"))
    if full is not None:
        if full.about:
            lines.append(_field("توضیحات", full.about))
        if full.admins_count:
            lines.append(_field("تعداد ادمین‌ها", full.admins_count))
        if full.online_count:
            lines.append(_field("آنلاین", f"{full.online_count:,}"))
        if full.slowmode_seconds:
            lines.append(f"• <b>مدت Slow mode:</b> {code(full.slowmode_seconds)} ثانیه")
        lines += _linked_chat_lines(response)
        lines += _invite_lines(full)
    return "\n".join(lines)


async def build_chat(client: TelegramClient, chat: Chat, log) -> str:
    lines = [
        "👥 <b>اطلاعات گروه (Basic)</b>\n",
        _field("عنوان", chat.title or "Unknown"),
        _field("ID", -chat.id),
    ]
    if chat.participants_count:
        lines.append(_field("تعداد اعضا", chat.participants_count))
    lines += _date_lines(chat)
    lines += _flag_lines(chat, (
        ("creator", "👑 Creator"),
        ("deactivated", "🚫 غیرفعال"),
        ("noforwards", "🚫 بدون فوروارد"),
    ))
    lines += _dc_lines(chat)

    response = await _full(client, GetFullChatRequest(chat.id), log)
    full = getattr(response, "full_chat", None)
    if full is not None:
        if full.about:
            lines.append(_field("توضیحات", full.about))
        lines += _invite_lines(full)
    return "\n".join(lines)
