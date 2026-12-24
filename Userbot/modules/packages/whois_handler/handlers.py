"""
Userbot/modules/packages/whois_handler/handlers.py
═════════════════════════════════════════════════════════════════
The WhoisHandler module class — command parsing, target resolution, the
result cache and delivery.

The report itself is built in ``builders.py``; limits live in
``const.py`` and help texts in ``info.py``.
═════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import re
import time

from telethon import TelegramClient, events
from telethon.extensions import html
from telethon.tl.types import Channel, Chat, User

from Userbot.core.context import ModuleContext
from Userbot.helpers.utils import (
    FLOOD_ERRORS,
    EntityResolutionError,
    flood_seconds,
    resolve_entity_by_id,
)
from Userbot.modules._infra.base import Module
from Userbot.modules.packages.whois_handler.builders import (
    build_channel,
    build_chat,
    build_user,
    code,
    from_markdown,
    text,
)
from Userbot.modules.packages.whois_handler.const import _CACHE_TTL_SECONDS, _CAPTION_LIMIT

#: What may follow `whois`. Anything else is an ordinary message.
_TARGET_RE = re.compile(
    r"@?[A-Za-z][A-Za-z0-9_]{3,31}"
    r"|[+-]?\d+"
    r"|(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/\S+",
)


def _utf16_len(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def _has_reply(header) -> bool:
    """
    True for a real reply. In a forum topic, a message that replies to
    nothing still carries a header pointing at the topic.
    """
    if header is None:
        return False
    return not (
        getattr(header, "forum_topic", False)
        and getattr(header, "reply_to_top_id", None) is None
    )


def _send_target(header) -> int | None:
    """The message a NEW message must reply to, to stay where the command was."""
    if header is None:
        return None
    if getattr(header, "reply_to_peer_id", None) is None:
        return getattr(header, "reply_to_msg_id", None)
    # A reply into another chat: only the topic id is valid here.
    if getattr(header, "forum_topic", False):
        return getattr(header, "reply_to_top_id", None)
    return None


def _id_cache_keys(raw_id: int) -> tuple[str, ...]:
    """The cache keys a typed numeric ID can mean, judged by its shape."""
    digits = str(raw_id)
    if digits.startswith("-100") and len(digits) > 4:
        return (f"Channel:{int(digits[4:])}",)
    if raw_id < 0:
        return (f"Chat:{-raw_id}", f"Channel:{-raw_id}")
    return (f"User:{raw_id}",)


class WhoisHandler(Module):
    """Display detailed information about users, channels, and groups."""

    def __init__(self, context: ModuleContext) -> None:
        super().__init__(context)
        # "Type:id" -> (expires_at_monotonic, report, photo)
        self._result_cache: dict[str, tuple[float, str, object]] = {}

    def setup(self, client: TelegramClient) -> None:
        self._add_handler(client, events.NewMessage(outgoing=True), self._on_command)
        self._log_info("WhoisHandler ready.")

    # ── Command ────────────────────────────────────────────────────────────

    async def _on_command(self, event) -> None:
        parts = (event.raw_text or "").split()
        if not parts or parts[0].lower() != "whois" or len(parts) > 2:
            return
        if len(parts) == 2 and not _TARGET_RE.fullmatch(parts[1]):
            return

        client = event.client
        header = getattr(event.message, "reply_to", None)
        await self._safe_edit(event, "🔍 در حال دریافت اطلاعات...")
        try:
            if len(parts) == 2:
                report, photo = await self._by_identifier(client, parts[1])
            elif _has_reply(header):
                report, photo = await self._by_sender(client, event.message)
            else:
                report, photo = await self._report(client, await client.get_entity(event.chat_id))
            await self._deliver(event, client, report, photo)
        except EntityResolutionError as exc:
            self._log_debug("Resolution failed: %s", exc.detail)
            await self._safe_edit(event, from_markdown(exc.user_message), parse_mode="html")
        except FLOOD_ERRORS as exc:
            self._log_warning("Whois FloodWait %ds.", flood_seconds(exc))
            await self._safe_edit(
                event, f"⏳ درخواست بیش از حد — لطفاً {flood_seconds(exc)} ثانیه صبر کنید.",
            )
        except Exception as exc:
            self._log_error("Whois error: %s", exc)
            await self._safe_edit(
                event, f"❌ خطا در دریافت اطلاعات: {code(exc)}", parse_mode="html",
            )

    # ── Targets ────────────────────────────────────────────────────────────

    async def _by_identifier(self, client: TelegramClient, identifier: str):
        try:
            target = int(identifier)
        except ValueError:
            try:
                entity = await client.get_entity(identifier.removeprefix("@"))
            except FLOOD_ERRORS:
                raise
            except Exception as exc:
                return f"❌ <b>یافت نشد:</b> {code(identifier)}\n\nخطا: {text(exc)}", None
            return await self._report(client, entity)

        for key in _id_cache_keys(target):
            if cached := self._get_cached(key):
                return cached
        return await self._report(client, await self._resolve_id(client, target))

    @staticmethod
    async def _resolve_id(client: TelegramClient, raw_id: int):
        try:
            return await resolve_entity_by_id(client, raw_id)
        except EntityResolutionError as not_a_user:
            if raw_id <= 0:
                raise
            # A positive number may also be a channel's internal id.
            try:
                return await resolve_entity_by_id(client, int(f"-100{raw_id}"))
            except EntityResolutionError:
                raise not_a_user from None

    async def _by_sender(self, client: TelegramClient, message):
        """
        Report the sender of the replied message. It is read from the chat it
        lives in: ids repeat between chats.
        """
        header = message.reply_to
        peer = getattr(header, "reply_to_peer_id", None)
        if peer is None:
            reply = await message.get_reply_message()
        else:
            msg_id = header.reply_to_msg_id
            reply = None if msg_id is None else await client.get_messages(peer, ids=msg_id)
        if reply is None:
            return "❌ پیام Reply‌شده در دسترس نیست.", None

        sender = await reply.get_sender()
        if sender is None and reply.sender_id:
            sender = await client.get_entity(reply.sender_id)
        if sender is None:
            return "❌ فرستنده پیام یافت نشد.", None
        return await self._report(client, sender)

    # ── Report and cache ───────────────────────────────────────────────────

    async def _report(self, client: TelegramClient, entity):
        """``(html_report, profile_photo_or_None)`` for a resolved entity."""
        key = f"{type(entity).__name__}:{entity.id}"
        if cached := self._get_cached(key):
            return cached

        photo, photo_count = await self._profile_photo(client, entity)
        if isinstance(entity, User):
            report = await build_user(client, entity, photo_count, self._log_debug)
        elif isinstance(entity, Channel):
            report = await build_channel(client, entity, self._log_debug)
        elif isinstance(entity, Chat):
            report = await build_chat(client, entity, self._log_debug)
        else:
            return f"❌ نوع موجودیت ناشناخته: {code(type(entity).__name__)}", None

        now = time.monotonic()
        self._result_cache = {k: v for k, v in self._result_cache.items() if v[0] > now}
        self._result_cache[key] = (now + _CACHE_TTL_SECONDS, report, photo)
        return report, photo

    def _get_cached(self, key: str) -> tuple[str, object] | None:
        entry = self._result_cache.get(key)
        if entry is None or time.monotonic() >= entry[0]:
            return None
        self._log_debug("Whois cache hit for %s.", key)
        return entry[1], entry[2]

    async def _profile_photo(self, client: TelegramClient, entity):
        """
        The newest public profile photo and the total number of photos.
        Only what the target's privacy settings expose; nothing is downloaded.
        """
        try:
            photos = await client.get_profile_photos(entity, limit=1)
        except FLOOD_ERRORS:
            raise
        except Exception as exc:
            self._log_debug("Profile photo unavailable: %s", exc)
            return None, None
        return (photos[0] if photos else None), getattr(photos, "total", None)

    # ── Delivery ───────────────────────────────────────────────────────────

    async def _deliver(self, event, client: TelegramClient, report: str, photo) -> None:
        """One photo+caption message when possible, otherwise a text edit."""
        # Telegram counts the visible text, in UTF-16 units, not the markup.
        if photo is not None and _utf16_len(html.parse(report)[0]) <= _CAPTION_LIMIT:
            try:
                await client.send_file(
                    await event.get_chat(),
                    file=photo,
                    caption=report,
                    parse_mode="html",
                    reply_to=_send_target(getattr(event.message, "reply_to", None)),
                )
            except FLOOD_ERRORS:
                raise
            except Exception as exc:
                # The placeholder still exists; fall through to a text reply.
                self._log_debug("Photo attach failed: %s", exc)
            else:
                # Remove the placeholder only once the result is delivered.
                try:
                    await event.delete()
                except Exception as exc:
                    self._log_debug("Placeholder delete failed: %s", exc)
                return

        # Not _safe_edit: a failure must not leave the placeholder on screen.
        await event.edit(report, parse_mode="html")
