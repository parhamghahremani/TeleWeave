"""
Userbot/modules/packages/info_handler/handlers.py
═════════════════════════════════════════════════════════════════
The InfoHandler module class — command dispatch and the report builder.

Assembles the `info` report: identifiers and timestamps, classification,
the per-type details (``details.py``), entities, and the sender / chat /
reply sections. HTML helpers live in ``formatting.py``, display labels in
``labels.py`` and help texts in ``info.py``.
═════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from collections import Counter

from telethon import TelegramClient, events
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.types import (
    Channel,
    Chat,
    Message,
    User,
    UserStatusOffline,
    UserStatusOnline,
)

from Userbot.helpers.utils import FLOOD_ERRORS, classify_message, format_user_flags
from Userbot.modules._infra.base import Module
from Userbot.modules.packages.info_handler.details import type_details
from Userbot.modules.packages.info_handler.formatting import code, field, text
from Userbot.modules.packages.info_handler.labels import _ENTITY_LABELS, _TYPE_LABELS

_DATE_FORMAT = "%Y-%m-%d %H:%M:%S UTC"


def _has_reply(msg: Message) -> bool:
    """
    True when *msg* really replies to something. In a forum topic, a message
    that replies to nothing still carries a header pointing at the topic.
    """
    header = getattr(msg, "reply_to", None)
    if header is None:
        return False
    return not (
        getattr(header, "forum_topic", False)
        and getattr(header, "reply_to_top_id", None) is None
    )


def _type_label(msg_type: str) -> str:
    return text(_TYPE_LABELS.get(msg_type, msg_type))


class InfoHandler(Module):
    def setup(self, client: TelegramClient) -> None:
        self._add_handler(client, events.NewMessage(outgoing=True), self._on_command)
        self._log_info("InfoHandler ready.")

    # ── Command ────────────────────────────────────────────────────────────

    async def _on_command(self, event) -> None:
        if (event.raw_text or "").strip().lower() != "info":
            return
        # "info" without a reply is an ordinary word: leave it alone.
        if not _has_reply(event.message):
            return

        try:
            reply = await self._fetch_reply(event.client, event.message)
            if reply is None:
                await self._safe_edit(event, "❌ پیام Reply‌شده در دسترس نیست.")
                return
            await self._safe_edit(event, "🔍 در حال جمع‌آوری اطلاعات...")
            report = await self._build_info(event.client, reply)
            # Not _safe_edit: a rejected report must not leave the
            # "collecting" text on screen.
            await event.edit(report, parse_mode="html")
        except Exception as exc:
            self._log_error("Info handler error: %s", exc)
            await self._safe_edit(
                event, f"❌ خطا در دریافت اطلاعات: {code(exc)}", parse_mode="html",
            )

    async def _fetch_reply(self, client: TelegramClient, msg: Message) -> Message | None:
        """
        The replied-to message, from the chat it actually lives in: ids
        repeat between chats, so a cross-chat reply must not be looked up
        in the local one.
        """
        header = msg.reply_to
        try:
            peer = getattr(header, "reply_to_peer_id", None)
            if peer is None:
                return await msg.get_reply_message()
            if header.reply_to_msg_id is None:
                return None
            return await client.get_messages(peer, ids=header.reply_to_msg_id)
        except FLOOD_ERRORS:
            raise
        except Exception as exc:
            self._log_debug("Could not fetch the replied message: %s", exc)
            return None

    # ── Report ─────────────────────────────────────────────────────────────

    async def _build_info(self, client: TelegramClient, msg: Message) -> str:
        msg_type = classify_message(msg)
        sections = [
            "📊 <b>تحلیل جامع پیام</b>",
            self._identifiers_section(msg),
            self._time_section(msg),
            self._statistics_section(msg),
            self._content_section(msg, msg_type),
            type_details(msg, msg_type),
            self._entities_section(msg),
            await self._sender_section(msg),
            await self._chat_section(client, msg),
            await self._reply_section(client, msg),
        ]
        return "\n\n".join(section for section in sections if section)

    @staticmethod
    def _identifiers_section(msg: Message) -> str:
        return "\n".join([
            "<b>🔗 شناسه‌ها:</b>",
            field("Message ID", msg.id),
            field("Chat ID", msg.chat_id),
            field("Sender ID", msg.sender_id),
        ])

    @staticmethod
    def _time_section(msg: Message) -> str:
        lines = ["<b>⏰ زمان:</b>"]
        if msg.date:
            lines.append(field("ارسال", msg.date.strftime(_DATE_FORMAT)))
        if msg.edit_date:
            lines.append(field("ویرایش", msg.edit_date.strftime(_DATE_FORMAT)))
        else:
            lines.append("• ویرایش: ویرایش نشده")
        return "\n".join(lines)

    @staticmethod
    def _statistics_section(msg: Message) -> str:
        lines = [
            field(label, value)
            for label, value in (("بازدید", msg.views), ("فوروارد", msg.forwards))
            if value is not None
        ]
        return "\n".join(["<b>📈 آمار:</b>", *lines]) if lines else ""

    @staticmethod
    def _content_section(msg: Message, msg_type: str) -> str:
        raw = msg.message or ""
        lines = [
            "<b>📝 محتوا:</b>",
            f"• نوع: <b>{_type_label(msg_type)}</b>",
            f"• متن: {code(len(raw))} کاراکتر | {code(len(raw.split()))} کلمه",
        ]
        flags = [
            label
            for attribute, label in (
                ("edit_date", "ویرایش‌شده"),
                ("fwd_from", "فوروارد شده"),
                ("pinned", "سنجاق شده"),
                ("silent", "بی‌صدا"),
                ("mentioned", "منشن شده"),
                ("out", "خروجی"),
                ("noforwards", "🚫 بدون فوروارد"),
                ("from_scheduled", "زمان‌بندی شده"),
            )
            if getattr(msg, attribute, None)
        ]
        if flags:
            lines.append(f"• ویژگی‌ها: {', '.join(flags)}")
        return "\n".join(lines)

    @staticmethod
    def _entities_section(msg: Message) -> str:
        if not msg.entities:
            return ""
        counts = Counter(_ENTITY_LABELS.get(type(e), "سایر") for e in msg.entities)
        lines = [f"<b>🧩 Entities یافت شده ({len(msg.entities)}):</b>"]
        for label, count in counts.most_common():
            lines.append(f"• {'🔗' if 'URL' in label else '🎨'} {count}× {text(label)}")
        return "\n".join(lines)

    async def _sender_section(self, msg: Message) -> str:
        try:
            sender = await msg.get_sender()
        except FLOOD_ERRORS:
            raise
        except Exception:
            sender = None

        lines = ["<b>👤 فرستنده:</b>"]
        if isinstance(sender, User):
            name = " ".join(p for p in (sender.first_name, sender.last_name) if p)
            lines.append(field("نام", name or "Unknown"))
            if sender.username:
                lines.append(f"• یوزرنیم: @{text(sender.username)}")
            lines.append(field("ID", sender.id))
            flags = format_user_flags(sender, include_self=False)
            lines.append(f"• وضعیت: {', '.join(flags) if flags else '👤 کاربر عادی'}")
            if isinstance(sender.status, UserStatusOnline):
                lines.append("• آنلاین: 🟢 Online")
            elif isinstance(sender.status, UserStatusOffline) and sender.status.was_online:
                lines.append(field("آخرین بازدید", sender.status.was_online.strftime(_DATE_FORMAT)))
        elif isinstance(sender, (Channel, Chat)):
            lines.append(f"• نوع: {self._group_kind(sender)}")
            lines.append(field("Title", sender.title))
            lines.append(field("ID", sender.id))
        else:
            lines.append(field("ID", msg.sender_id))
            lines.append("• وضعیت: ❓ در دسترس نیست")
        return "\n".join(lines)

    @staticmethod
    def _group_kind(entity) -> str:
        if isinstance(entity, Chat):
            return "👥 Group (Basic)"
        if entity.broadcast:
            return "📢 Channel"
        if entity.megagroup:
            return "👥 Supergroup"
        return "📢 Channel/Group"

    async def _chat_section(self, client: TelegramClient, msg: Message) -> str:
        try:
            chat = await msg.get_chat()
        except FLOOD_ERRORS:
            raise
        except Exception:
            chat = None

        lines = ["<b>🌐 چت:</b>"]
        if isinstance(chat, User):
            lines.append("• نوع: 🤖 چت با ربات" if chat.bot else "• نوع: 👤 چت خصوصی")
            if chat.username:
                lines.append(f"• لینک: t.me/{text(chat.username)}")
        elif isinstance(chat, (Channel, Chat)):
            lines.append(f"• نوع: {self._group_kind(chat)}")
            lines.append(field("Title", chat.title))
            if username := getattr(chat, "username", None):
                lines.append(f"• لینک: t.me/{text(username)}")
            if count := await self._member_count(client, chat):
                lines.append(field("اعضا", count))
        else:
            lines.append(field("Chat ID", msg.chat_id))
        return "\n".join(lines)

    async def _member_count(self, client: TelegramClient, chat) -> int | None:
        """The member count; channels usually need the full-chat request."""
        count = getattr(chat, "participants_count", None)
        if count or not isinstance(chat, Channel):
            return count
        try:
            full = await client(GetFullChannelRequest(chat))
        except Exception as exc:
            # Optional detail: not worth losing the whole report over.
            self._log_debug("Member count unavailable: %s", exc)
            return None
        return full.full_chat.participants_count

    async def _reply_section(self, client: TelegramClient, msg: Message) -> str:
        if not _has_reply(msg):
            return ""
        reply = await self._fetch_reply(client, msg)
        if reply is None:
            return ""
        lines = [
            "<b>↩️ Reply به:</b>",
            field("Message ID", reply.id),
            f"• نوع: {_type_label(classify_message(reply))}",
        ]
        if reply.sender_id:
            lines.append(field("Sender ID", reply.sender_id))
        if reply.message:
            lines.append(field("Preview", reply.message, 100))
        return "\n".join(lines)
