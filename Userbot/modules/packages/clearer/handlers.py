"""
Userbot/modules/packages/clearer/handlers.py
═════════════════════════════════════════════════════════════════
The Clearer module class — command dispatch and the scan/delete flow.

The behavioural core of the module. It holds the per-session bot-sender
cache and the running `clear` tasks. Argument parsing lives in
``filters.py``.

v3.2.5: the type filters and the valid-argument set moved to
``filters.py`` (see that file for the `clear all` fix), and the help
texts moved to ``info.py``.
═════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import asyncio
import time

from telethon import TelegramClient, events
from telethon.tl.types import DocumentAttributeFilename, User

from Userbot.core.context import ModuleContext
from Userbot.helpers.utils import (
    FLOOD_ERRORS,
    MESSAGE_TYPES,
    batch_delete,
    classify_message,
    flood_seconds,
    is_audio,
)
from Userbot.modules._infra.base import Module
from Userbot.modules.packages.clearer.filters import (
    TYPE_FILTERS,
    ClearRequest,
    parse_args,
)

_FLOOD_RETRIES = 3
_MAX_FLOOD_WAIT = 600     # longer waits are not slept through
_SCOPE_LABELS = {"all": "همه", "self": "خودم", "bot": "ربات‌ها"}
_LIMIT_NOTE = (
    "• ⚠️ اسکن به دلیل محدودیت تعداد متوقف شد — "
    "ممکن است پیام‌های قدیمی‌تری باقی مانده باشند"
)
_INCOMPLETE_NOTE = (
    "• ⚠️ اسکن ناقص ماند — ممکن است پیام‌های بیشتری باقی مانده باشند"
)


def _message_type(msg) -> str:
    """classify_message(), except audio and voice are `other` even with a caption."""
    return "other" if is_audio(msg.media) else classify_message(msg)


def _file_name(msg) -> str:
    document = getattr(msg.media, "document", None)
    for attr in document.attributes if document else []:
        if isinstance(attr, DocumentAttributeFilename):
            return attr.file_name
    return ""


class Clearer(Module):
    def __init__(self, context: ModuleContext) -> None:
        super().__init__(context)
        # Per-session cache: sender_id → is_bot (bool).
        # Populated lazily in _is_bot_sender() to avoid per-message
        # get_entity() calls (which were a hidden FloodWait risk).
        self._bot_peer_cache: dict[int, bool] = {}
        # chat id -> running clear. One per chat: two would overlap.
        self._active_clears: dict[int, asyncio.Task] = {}

    def setup(self, client: TelegramClient) -> None:
        self._add_handler(client, events.NewMessage(outgoing=True), self._on_command)
        self._log_info("Clearer ready.")

    def teardown(self, client: TelegramClient) -> None:
        for task in self._active_clears.values():
            task.cancel()
        self._active_clears.clear()
        self._bot_peer_cache.clear()
        super().teardown(client)

    # ── Command dispatcher ─────────────────────────────────────────────────

    async def _on_command(self, event) -> None:
        parts = (event.raw_text or "").split(maxsplit=1)
        if not parts or parts[0].lower() != "clear":
            return

        # Strict validation: an invalid command is silently ignored.
        request = parse_args(parts[1] if len(parts) > 1 else "")
        if request is None:
            return

        chat_id = event.chat_id
        if chat_id in self._active_clears:
            await self._safe_edit(
                event,
                "⏳ یک عملیات `clear` دیگر در همین چت در حال اجراست — لطفاً صبر کنید."
            )
            return

        # A separate task, so unloading can stop it without cancelling the
        # caller (which may be the reaction handler).
        task = asyncio.create_task(self._run_clear(event.client, event, request))
        self._active_clears[chat_id] = task
        try:
            await task
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            await self._safe_edit(event, "⏹️ پاک‌سازی متوقف شد.")
        except FLOOD_ERRORS as exc:
            wait = flood_seconds(exc)
            self._log_warning("Clear FloodWait %ds.", wait)
            await self._safe_edit(
                event, f"⏳ درخواست بیش از حد — لطفاً {wait} ثانیه صبر کنید."
            )
        finally:
            if self._active_clears.get(chat_id) is task:
                del self._active_clears[chat_id]

    # ── Main clear logic ───────────────────────────────────────────────────

    async def _run_clear(
        self, client: TelegramClient, event, request: ClearRequest
    ) -> None:
        """Scan the chat history, delete the matches and report.

        In private chats both sides are processed. In groups and channels,
        scope "all"/"self" asks Telegram for the user's own messages only
        (``from_user='me'``); scope "bot" scans everything.
        """
        chat_id = event.chat_id
        history_limit = self.context.settings.history_limit
        is_private = bool(event.is_private)
        use_from_user = (not is_private) and request.scope in ("all", "self")

        self._log_debug(
            "[Account%d] _run_clear start: chat_id=%s, is_private=%s, "
            "use_from_user=%s, scope=%s, history_limit=%d",
            self.cfg.index, chat_id, is_private, use_from_user,
            request.scope, history_limit,
        )

        type_label = self._format_type_label(request.target_types)
        try:
            status_msg = await event.edit(
                f"🔍 **در حال اسکن...**\n"
                f"• نوع: {type_label}\n"
                f"• محدوده: {_SCOPE_LABELS[request.scope]}\n"
                f"• حداکثر: `{history_limit}` پیام"
            )
        except Exception as exc:
            self._log_error("Failed to create status message: %s", exc)
            return

        # Never delete the command or the status message.
        skip_ids: set[int] = {event.message.id}
        # The status may live in Saved Messages (MockEvent fallback); its
        # id must not shield an unrelated message in this chat.
        if status_msg and status_msg.id and getattr(status_msg, "chat_id", chat_id) == chat_id:
            skip_ids.add(status_msg.id)

        start_time = time.monotonic()
        matches, scanned, complete = await self._scan(
            client, chat_id, request, skip_ids, use_from_user
        )
        limit_hit = scanned >= history_limit

        if not matches:
            lines = [
                "ℹ️ **پیامی یافت نشد**",
                f"• اسکن شده: `{scanned}` پیام",
                f"• نوع: {type_label}",
                f"• زمان: `{time.monotonic() - start_time:.2f}s`",
            ]
            if not complete:
                lines.append(_INCOMPLETE_NOTE)
            if limit_hit:
                lines.append(_LIMIT_NOTE)
            await self._safe_edit(status_msg, "\n".join(lines))
            self._track_delete_task(status_msg, 6.0)
            return

        await self._safe_edit(
            status_msg,
            f"🗑 **در حال حذف `{len(matches)}` پیام...**\n"
            f"• اسکن شده: `{scanned}` پیام"
        )
        deleted = await batch_delete(client, chat_id, list(matches), batch_size=100)
        failed = len(matches) - deleted

        lines = [
            "⚠️ **پاک‌سازی با محدودیت انجام شد**" if failed > 0
            else "✅ **پاک‌سازی کامل شد**",
            "",
            "📊 **آمار:**",
            f"• اسکن شده: `{scanned}`",
            f"• حذف شده: `{deleted}`",
        ]
        if failed > 0:
            lines.append(f"• ناموفق: `{failed}`")
        if not complete:
            lines.append(_INCOMPLETE_NOTE)
        if limit_hit:
            lines.append(_LIMIT_NOTE)
        lines += [f"• زمان: `{time.monotonic() - start_time:.2f}s`", "", "🏷 **بر اساس نوع:**"]
        found = list(matches.values())
        lines += [f"  • `{t}`: {found.count(t)}" for t in MESSAGE_TYPES if t in found]
        await self._send_report(client, chat_id, status_msg, "\n".join(lines))

    async def _scan(
        self,
        client: TelegramClient,
        chat_id: int,
        request: ClearRequest,
        skip_ids: set[int],
        use_from_user: bool,
    ) -> tuple[dict[int, str], int, bool]:
        """
        Return (matching id -> type, messages scanned, scan completed).

        A flood wait is slept through and the scan resumes where it stopped.
        """
        limit = self.context.settings.history_limit
        matches: dict[int, str] = {}
        scanned, offset_id, floods = 0, 0, 0

        while scanned < limit:
            # wait_time=1 paces GetHistoryRequest. The extra slots are for
            # the skipped messages, which do not count towards the limit.
            kwargs: dict = dict(
                limit=limit - scanned + len(skip_ids), offset_id=offset_id, wait_time=1
            )
            if use_from_user:
                kwargs["from_user"] = "me"
            try:
                async for msg in client.iter_messages(chat_id, **kwargs):
                    if msg.id not in skip_ids:
                        msg_type = await self._match(client, msg, request)
                        if msg_type:
                            matches[msg.id] = msg_type
                        scanned += 1
                    # Advanced only once handled, so a retry skips nothing.
                    offset_id = msg.id
                    if scanned >= limit:
                        break
                return matches, scanned, True
            except FLOOD_ERRORS as exc:
                floods += 1
                wait = flood_seconds(exc)
                if floods > _FLOOD_RETRIES or wait > _MAX_FLOOD_WAIT:
                    self._log_warning("Scan stopped by FloodWait %ds.", wait)
                    return matches, scanned, False
                self._log_warning("Scan FloodWait %ds, resuming after it.", wait)
                await asyncio.sleep(wait + 1)
            except Exception as exc:
                self._log_error("Scan error: %s", exc)
                return matches, scanned, False

        return matches, scanned, True

    async def _match(
        self, client: TelegramClient, msg, request: ClearRequest
    ) -> str | None:
        """The message's type if the request selects it, else None."""
        if getattr(msg, "pinned", False):
            return None
        if not await self._matches_scope(client, msg, request.scope):
            return None
        msg_type = _message_type(msg)
        if msg_type not in request.target_types:
            return None
        if msg_type == "file" and request.file_filter:
            if not request.file_filter.selects(_file_name(msg)):
                return None
        return msg_type

    async def _send_report(
        self, client: TelegramClient, chat_id: int, status_msg, text: str
    ) -> None:
        """Show the report (a new message if the status one is gone), then expire it."""
        report_msg = status_msg
        try:
            await status_msg.edit(text)
        except Exception:
            try:
                report_msg = await client.send_message(chat_id, text)
            except Exception as exc:
                self._log_error("Failed to send result: %s", exc)
        self._track_delete_task(report_msg, 6.0)

    # ── Helpers ─────────────────────────────────────────────────────────────

    async def _matches_scope(self, client: TelegramClient, msg, scope: str) -> bool:
        """Check if a message matches the requested scope (all/self/bot).

        Scope "all": returns True unconditionally — no sender check is needed
        here. In non-private chats `from_user='me'` was already applied at the
        iter_messages level (server-side); in private chats the whole chat is
        in scope.

        Scope "self": the sender is ALWAYS re-checked client-side against
        base._get_me_id() (a per-client cache — a dict lookup, not an API
        call), whatever the chat type. In non-private chats that is redundant
        with the server-side `from_user='me'` filter, and it is deliberately
        left that way: a wrong `is_private` flag (for example on a MockEvent
        built for a reaction command) therefore cannot widen "clear self" to
        other people's messages. (v3.1.10: this docstring used to say the
        check only happened for private chats; the code never worked that
        way.)

        For scope "bot", sender.bot is checked via _is_bot_sender() which uses
        a local cache (self._bot_peer_cache) to avoid a get_entity() call per
        message.
        """
        if scope == "all":
            return True

        if scope == "self":
            me_id = await self._get_me_id(client)
            if me_id is None:
                return False
            return getattr(msg, "sender_id", None) == me_id

        return await self._is_bot_sender(client, msg)  # scope "bot"

    async def _is_bot_sender(self, client: TelegramClient, msg) -> bool:
        """Return True if the message was sent by a bot.

        Uses self._bot_peer_cache (keyed on sender_id) to avoid a
        get_entity() call for every message. Only the first occurrence of a
        given sender_id triggers an API call; subsequent messages from the
        same sender use the cached result.

        Flood errors propagate so the scan can wait and retry. Only definitive
        answers are cached; other failures count as "not a bot" this time.
        """
        sender_id = getattr(msg, "sender_id", None)
        if sender_id is None:
            return False

        # Return cached result if available
        if sender_id in self._bot_peer_cache:
            return self._bot_peer_cache[sender_id]

        # Try msg.sender first — it may already be populated (no API call)
        try:
            sender = getattr(msg, "sender", None)
            if isinstance(sender, User):
                result = bool(getattr(sender, "bot", False))
                self._bot_peer_cache[sender_id] = result
                return result
        except Exception:
            pass

        # Fall back to an explicit get_entity() call (one per unique sender)
        try:
            entity = await client.get_entity(sender_id)
            result = isinstance(entity, User) and bool(getattr(entity, "bot", False))
            self._bot_peer_cache[sender_id] = result
            return result
        except FLOOD_ERRORS:
            raise
        except (ValueError, TypeError):   # the sender cannot be resolved
            self._bot_peer_cache[sender_id] = False
            return False
        except Exception as exc:
            self._log_debug("get_entity(%s) failed: %s", sender_id, exc)
            return False

    @staticmethod
    def _format_type_label(target_types: set[str]) -> str:
        """Format target types as a readable Persian label."""
        if target_types == TYPE_FILTERS["all"]:
            return "**همه انواع**"
        if target_types == TYPE_FILTERS["default"]:
            return "**متن + لینک**"
        if target_types == TYPE_FILTERS["media"]:
            return "**رسانه‌ها** (عکس/ویدیو/فایل)"

        names = {
            "txt":  "متن",
            "link": "لینک",
            "pic":  "عکس",
            "vid":  "ویدیو",
            "file": "فایل",
            "other": "سایر",
        }
        labels = [f"`{t}` ({names.get(t, t)})" for t in sorted(target_types)]
        return "، ".join(labels)
