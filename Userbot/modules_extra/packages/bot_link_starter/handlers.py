"""
Userbot/modules_extra/packages/bot_link_starter/handlers.py
════════════════════════════════════════════════════════════════
The BotLinkStarter module class — the command and the start loop.

Which links the command is about
────────────────────────────────
A link made with "create link" lives only in a message entity, and Telegram
keeps just the formatting entities in a quote. So the ORIGINAL message is
always read first, limited to the quoted stretch. The quote's own text is
used on its own only when the original cannot be fetched, and the user is
told that hidden links may be missing.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from telethon import TelegramClient, events
from telethon.tl.types import MessageMediaDocument, MessageMediaPhoto, User

from Userbot.core.context import ModuleContext
from Userbot.helpers.utils import FLOOD_ERRORS, flood_seconds, get_inline_button_url
from Userbot.modules._infra.base import Module
from Userbot.modules_extra.packages.bot_link_starter.links import (
    BotLink,
    collect_links,
    links_from_lines,
    locate_quote,
    parse_bot_link,
)

_COMMANDS = ("start", "/start")

#: Seconds between two starts.
DEFAULT_DELAY = 3.0
#: Seconds to wait for a bot's answer.
DEFAULT_TIMEOUT = 30.0
#: A bot often sends several messages; it is done after this much silence.
QUIET_PERIOD = 3.0
#: A flood wait up to this long is slept through; a longer one ends the run.
MAX_FLOOD_WAIT = 120
#: How many flood waits one request may sit out.
FLOOD_RETRIES = 2
#: Kept below Telegram's 4096 limit (counted in UTF-16 units).
REPORT_LIMIT = 3800

# Outcome of one start.
_ANSWERED = "answered"
_GATED = "gated"      # answered with a join button and no media
_SILENT = "silent"
_FAILED = "failed"

# Where the links came from.
_SRC_RANGE = "range"
_SRC_QUOTE_ONLY = "quote_only"
_SRC_FULL = "full"

_SOURCE_LABELS = {
    _SRC_RANGE: "بخش Quote‌شده",
    _SRC_QUOTE_ONLY: "متن Quote (پیام اصلی در دسترس نبود؛ لینک‌های پشت متن ممکن است جا مانده باشند)",
    _SRC_FULL: "کل پیام Reply‌شده",
}


@dataclass(slots=True)
class _Selection:
    links: list[BotLink]
    source: str
    #: Quoted labels skipped because they match several different links.
    ambiguous: int = 0


class _FloodAbort(Exception):
    def __init__(self, seconds: int) -> None:
        super().__init__(seconds)
        self.seconds = seconds


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _chunks(lines: list[str]) -> list[str]:
    """Join report lines into messages that fit Telegram's size limit."""
    chunks: list[str] = []
    current = ""
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if current and _utf16_len(candidate) > REPORT_LIMIT:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _describe(link: BotLink) -> str:
    """``@bot · payload`` — tells several starts of one bot apart."""
    text = f"`@{link.username}`"
    if link.payload:
        payload = link.payload.replace("`", "")
        text += f" · `{payload[:40]}{'…' if len(payload) > 40 else ''}`"
    return text


def _is_join_request(replies: list) -> bool:
    """
    Heuristic for "join our channel first": no reply carries a file, and one
    of them has a URL button to a Telegram chat that is not a start link.
    """
    # A link preview is not a file, so only real photo/document media count.
    if any(isinstance(getattr(m, "media", None), (MessageMediaDocument, MessageMediaPhoto)) for m in replies):
        return False
    for message in replies:
        for row in getattr(getattr(message, "reply_markup", None), "rows", None) or ():
            for button in row.buttons:
                url = (get_inline_button_url(button) or "").lower()
                if "t.me/" not in url and "telegram.me/" not in url:
                    continue
                link = parse_bot_link(url)
                if link is None or link.payload is None:
                    return True
    return False


class BotLinkStarter(Module):
    """Start the bot links inside a Quote & Reply, one after another."""

    def __init__(self, context: ModuleContext) -> None:
        super().__init__(context)
        self.delay: float = DEFAULT_DELAY
        self.timeout: float = DEFAULT_TIMEOUT
        self.quiet: float = QUIET_PERIOD
        #: The one run in progress (commands only come from Saved Messages).
        self._run_task: asyncio.Task | None = None
        #: (bot id, queue of its messages) while a start awaits an answer.
        self._waiting: tuple[int, asyncio.Queue] | None = None

    def setup(self, client: TelegramClient) -> None:
        self._add_handler(client, events.NewMessage(outgoing=True), self._on_command)
        self._add_handler(client, events.NewMessage(incoming=True), self._on_bot_message)
        self._log_info("BotLinkStarter ready.")

    def teardown(self, client: TelegramClient) -> None:
        # Stops the run wherever it is: waiting, sleeping or sending.
        if self._run_task is not None and not self._run_task.done():
            self._run_task.cancel()
        self._waiting = None
        super().teardown(client)

    # ── Command ───────────────────────────────────────────────────────────

    async def _on_command(self, event) -> None:
        if (event.raw_text or "").strip().lower() not in _COMMANDS:
            return
        if not await self._is_saved_messages(event):
            return

        # No await between the check and the claim, so two quick commands
        # cannot both get through.
        if self._run_task is not None and not self._run_task.done():
            await self._safe_edit(
                event, "⏳ یک اجرای `start` دیگر در حال انجام است — لطفاً صبر کنید.",
            )
            return
        task = self._run_task = asyncio.current_task()
        try:
            await self._handle(event)
        finally:
            if self._run_task is task:
                self._run_task = None

    async def _handle(self, event) -> None:
        reply_to = getattr(event.message, "reply_to", None)
        if reply_to is None:
            await self._safe_edit(
                event,
                "❌ این دستور فقط با **Quote & Reply** کار می‌کند.\n\n"
                "بخشی از پیام حاوی لینک‌ها را Quote & Reply کنید و سپس `start` را بفرستید.",
            )
            return

        selection = await self._collect_links(event, reply_to)
        if not selection.links:
            await self._safe_edit(event, self._no_links_message(selection))
            return
        await self._run_starts(event, selection)

    @staticmethod
    def _no_links_message(selection: _Selection) -> str:
        if selection.ambiguous:
            return (
                "❌ متن انتخاب‌شده با چند لینک متفاوت هم‌خوانی دارد و مشخص نیست "
                "منظور کدام است.\n\nبخش بزرگ‌تری از پیام را Quote کنید."
            )
        return (
            f"❌ هیچ لینک باتِ تلگرامی پیدا نشد.\nبررسی‌شده: {_SOURCE_LABELS[selection.source]}\n\n"
            "لینک‌هایی مثل `https://t.me/MyBot?start=ref123` پشتیبانی می‌شوند."
        )

    # ── Finding the links ─────────────────────────────────────────────────

    async def _collect_links(self, event, reply_to) -> _Selection:
        quote_text = getattr(reply_to, "quote_text", None)
        replied = await self._fetch_replied(event, reply_to)

        if not quote_text:
            links = [] if replied is None else collect_links(replied.message, replied.entities)
            return _Selection(links, _SRC_FULL)

        if replied is None:
            links = collect_links(quote_text, getattr(reply_to, "quote_entities", None))
            return _Selection(links, _SRC_QUOTE_ONLY)

        span = locate_quote(quote_text, getattr(reply_to, "quote_offset", None), replied.message)
        if span is not None:
            # The selection is known exactly; never look outside it.
            return _Selection(collect_links(replied.message, replied.entities, span), _SRC_RANGE)

        self._log_debug("Quote not locatable as a range; matching line by line.")
        links, ambiguous = links_from_lines(quote_text, replied.message, replied.entities)
        return _Selection(links, _SRC_RANGE, ambiguous)

    async def _fetch_replied(self, event, reply_to):
        """
        Fetch the replied-to message from the chat it actually lives in.

        When the header names another peer, only that peer is asked: message
        ids repeat between chats, so looking the id up locally could return
        an unrelated message.
        """
        peer = getattr(reply_to, "reply_to_peer_id", None)
        try:
            if peer is None:
                return await event.get_reply_message()
            msg_id = getattr(reply_to, "reply_to_msg_id", None)
            if msg_id is None:
                return None
            return await event.client.get_messages(peer, ids=msg_id)
        except Exception as exc:
            self._log_warning("Could not fetch the replied message: %s", exc)
            return None

    # ── The start loop ────────────────────────────────────────────────────

    async def _run_starts(self, event, selection: _Selection) -> None:
        links = selection.links
        total = len(links)
        done: list[tuple[BotLink, str, str]] = []
        note = ""
        head = f"🚀 شروع {total} لینک از {_SOURCE_LABELS[selection.source]}"
        if selection.ambiguous:
            head += f"\n⚠️ {selection.ambiguous} عنوانِ مبهم نادیده گرفته شد."

        try:
            for index, link in enumerate(links, 1):
                await self._safe_edit(
                    event, f"{head}\n**({index}/{total})** در حال استارت {_describe(link)}…",
                )
                done.append((link, *await self._start_one(event.client, link)))
                if index < total:
                    await asyncio.sleep(self.delay)
        except _FloodAbort as flood:
            note = f"⛔ توقف: تلگرام {flood.seconds} ثانیه محدودیت (FloodWait) اعمال کرد."
        except asyncio.CancelledError:
            await self._report(event, done, total, "⛔ اجرا متوقف شد (ماژول غیرفعال یا بارگذاری مجدد شد).")
            raise

        if selection.ambiguous:
            note += f"\n⚠️ {selection.ambiguous} عنوانِ مبهم نادیده گرفته شد."
        await self._report(event, done, total, note.strip())

    async def _with_flood_retry(self, request):
        """Await ``request()``, sitting out short flood waits."""
        for attempt in range(FLOOD_RETRIES + 1):
            try:
                return await request()
            except FLOOD_ERRORS as exc:
                wait = flood_seconds(exc)
                if wait > MAX_FLOOD_WAIT or attempt == FLOOD_RETRIES:
                    raise _FloodAbort(wait) from exc
                self._log_warning("FloodWait %ds — waiting.", wait)
                await asyncio.sleep(wait + 1)

    async def _start_one(self, client: TelegramClient, link: BotLink) -> tuple[str, str]:
        """Send the start command to one bot; return ``(outcome, error)``."""
        try:
            entity = await self._with_flood_retry(lambda: client.get_entity(link.username))
        except _FloodAbort:
            raise
        except Exception as exc:
            return _FAILED, f"resolve failed: {exc}"

        # A t.me/name link may be a person, a group or a channel. Sending
        # "/start" to any of those would be a visible, unwanted message.
        if not (isinstance(entity, User) and entity.bot):
            return _FAILED, "not a bot"

        # Listen BEFORE sending, so a fast answer cannot be missed.
        queue: asyncio.Queue = asyncio.Queue()
        self._waiting = (entity.id, queue)
        try:
            try:
                # parse_mode=None keeps the payload exactly as written.
                sent = await self._with_flood_retry(
                    lambda: client.send_message(entity, link.command, parse_mode=None)
                )
            except _FloodAbort:
                raise
            except Exception as exc:
                return _FAILED, str(exc)

            replies = await self._wait_replies(queue, sent.id)
        finally:
            self._waiting = None

        if not replies:
            return _SILENT, ""
        return (_GATED if _is_join_request(replies) else _ANSWERED), ""

    async def _wait_replies(self, queue: asyncio.Queue, sent_id: int) -> list:
        """
        Collect the bot's messages newer than ours, until it goes quiet.

        Older ids are late answers to an earlier start and are ignored.
        ``self.timeout`` caps the whole wait.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        replies: list = []
        while (remaining := deadline - loop.time()) > 0:
            wait = min(self.quiet, remaining) if replies else remaining
            try:
                message = await asyncio.wait_for(queue.get(), wait)
            except TimeoutError:
                break
            if message.id > sent_id:
                replies.append(message)
        return replies

    async def _on_bot_message(self, event) -> None:
        # Fires for every incoming message, so the idle case must cost nothing.
        if self._waiting is None:
            return
        bot_id, queue = self._waiting
        if event.sender_id == bot_id and event.is_private:
            queue.put_nowait(event.message)

    # ── Reporting ─────────────────────────────────────────────────────────

    async def _report(
        self, event, done: list[tuple[BotLink, str, str]], total: int, note: str = "",
    ) -> None:
        lines = ["**📋 نتیجهٔ استارت لینک‌ها**"]
        if note:
            lines.append(note)

        counts = {}
        for outcome, title in (
            (_ANSWERED, "✅ پاسخ گرفت"),
            (_GATED, "🔒 نیاز به بررسی (احتمالاً عضویت اجباری)"),
            (_SILENT, "⚠️ ارسال شد، پاسخی نیامد"),
            (_FAILED, "❌ ناموفق"),
        ):
            items = [(link, error) for link, result, error in done if result == outcome]
            counts[outcome] = len(items)
            if not items:
                continue
            lines.append(f"\n{title} ({len(items)}):")
            for link, error in items:
                reason = f" — {' '.join(error.split())[:120]}" if error else ""
                lines.append(f"  • {_describe(link)}{reason}")

        sent = len(done) - counts[_FAILED]
        lines.append(f"\nمجموع: `{sent}` از `{total}` لینک ارسال شد")
        if len(done) < total:
            lines.append(f"انجام‌نشده: `{total - len(done)}`")

        first, *rest = _chunks(lines)
        await self._safe_edit(event, first)
        for chunk in rest:
            try:
                await event.respond(chunk)
            except Exception as exc:
                self._log_warning("Could not send the rest of the report: %s", exc)
                break

        self._log_info(
            "BotLinkStarter finished: %d/%d answered, %d gated, %d silent, %d failed.",
            counts[_ANSWERED], total, counts[_GATED], counts[_SILENT], counts[_FAILED],
        )
