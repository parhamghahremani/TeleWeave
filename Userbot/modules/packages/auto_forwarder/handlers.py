"""
Userbot/modules/packages/auto_forwarder/handlers.py
═════════════════════════════════════════════════════════════════
The AutoForwarder module class — the forwarding flow and the commands.

Settings precedence: the global settings apply to every bot, except for
the types a bot explicitly overrides. An override stays until
``autofor reset`` is used in that bot's chat.

Loop protection: a bot usually answers what it is sent, so identical
content is not sent back twice within a short window, and a bot that
triggers too many sends is paused.

The content classification and the defaults live in ``content.py``, the
help texts in ``info.py``.
═════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import asyncio
import shutil
import time
from collections import deque

from telethon import TelegramClient, events
from telethon import errors as tl_errors
from telethon.tl.types import MessageMediaWebPage, User

from Userbot.core.context import ModuleContext
from Userbot.helpers.utils import (
    FLOOD_ERRORS,
    flood_seconds,
    read_json_file,
    safe_delete,
    write_json_file_atomic,
)
from Userbot.modules._infra.base import Module
from Userbot.modules.packages.auto_forwarder.content import (
    _ALBUM_MAX,
    _ALL_CONTENT_TYPES,
    _DEFAULT,
    _GROUP_DELAY,
    _album_kind,
    _content_type,
    _fingerprint,
)

_SETTINGS_VERSION = 2
_DUPLICATE_WINDOW = 60.0     # identical content is not sent back again
_RATE_WINDOW = 60.0
_RATE_LIMIT = 20             # send operations (text / file / album) per bot
_PAUSE_SECONDS = 600.0
_FLOOD_RETRIES = 3
_MAX_FLOOD_WAIT = 600        # longer waits are not slept through
_STATUS_CHUNK = 3500

_TYPE_LIST = "`txt`, `link`, `pic`, `vid`, `file`, `caption`, `all`"
_NOT_SAVED = "\n⚠️ تنظیم روی دیسک ذخیره نشد و بعد از راه‌اندازی مجدد از بین می‌رود."


def _flag(value: bool) -> str:
    return "✅ ON" if value else "❌ OFF"


class AutoForwarder(Module):
    def __init__(self, context: ModuleContext) -> None:
        super().__init__(context)
        self._global: dict[str, bool] = _DEFAULT.copy()
        # bot id -> only the types explicitly set for that bot
        self._bots: dict[int, dict[str, bool]] = {}
        # bot id -> [(message, content type), ...] waiting to be grouped
        self._queues: dict[int, list] = {}
        self._timers: dict[int, asyncio.Task] = {}      # sleeping debouncers
        self._tasks: set[asyncio.Task] = set()          # everything cancellable
        self._locks: dict[int, asyncio.Lock] = {}       # one sender per bot
        self._recent: dict[int, deque] = {}             # (time, fingerprint)
        self._sends: dict[int, deque] = {}              # send times
        self._paused: dict[int, float] = {}             # bot id -> resume time
        self._save_blocked = False
        self._settings_file = self.cfg.settings_dir / "autoforward.json"

    def setup(self, client: TelegramClient) -> None:
        self._load()
        self._add_handler(client, events.NewMessage(incoming=True), self._on_incoming)
        self._add_handler(client, events.NewMessage(outgoing=True), self._on_command)
        self._log_info("[Account%d] AutoForwarder ready.", self.cfg.index)

    def teardown(self, client: TelegramClient) -> None:
        for task in self._tasks:
            task.cancel()
        for state in (self._tasks, self._timers, self._queues, self._locks,
                      self._recent, self._sends, self._paused):
            state.clear()
        super().teardown(client)

    # ── Settings ──────────────────────────────────────────────────────────

    def _load(self) -> None:
        self._global, self._bots = _DEFAULT.copy(), {}
        self._save_blocked = False
        data, err = read_json_file(self._settings_file)
        if err is None and data is not None:
            try:
                self._apply_data(data)
                return
            except Exception as exc:
                err = exc
        if err is not None:
            self._log_error("[Account%d] AutoForwarder load error: %s", self.cfg.index, err)
            self._backup_settings()

    def _apply_data(self, data: dict) -> None:
        """Parse *data* completely before replacing the current settings."""
        stored_global = data.get("global", {})
        # Only a real JSON `true` enables anything.
        settings = {k: stored_global.get(k) is True for k in _DEFAULT}

        legacy = data.get("version") != _SETTINGS_VERSION
        bots: dict[int, dict[str, bool]] = {}
        for bot_id, stored in data.get("bots", {}).items():
            entry = {k: stored[k] is True for k in _DEFAULT if k in stored}
            if legacy:
                # Old files could hold full snapshots: there, only values
                # that differ from the global are real overrides.
                entry = {k: v for k, v in entry.items() if v != settings[k]}
            if entry:
                bots[int(bot_id)] = entry

        self._global, self._bots = settings, bots
        if legacy:
            self._save()

    def _backup_settings(self) -> None:
        backup = self._settings_file.with_name(
            f"{self._settings_file.name}.corrupt-{int(time.time())}"
        )
        try:
            shutil.copy2(self._settings_file, backup)
            self._log_warning("Unreadable settings backed up to %s", backup.name)
        except OSError as exc:
            # Never overwrite a file we could neither read nor copy.
            self._save_blocked = True
            self._log_error("Settings backup failed, saving disabled: %s", exc)

    def _save(self) -> bool:
        if self._save_blocked:
            return False
        err = write_json_file_atomic(
            self._settings_file,
            {
                "version": _SETTINGS_VERSION,
                "global": self._global,
                "bots": {str(k): v for k, v in self._bots.items()},
            },
            indent=4,
        )
        if err is not None:
            self._log_error("[Account%d] AutoForwarder save error: %s", self.cfg.index, err)
        return err is None

    def _effective(self, bot_id: int) -> dict[str, bool]:
        """The global settings with this bot's overrides layered on top."""
        return {**self._global, **self._bots.get(bot_id, {})}

    # ── Incoming messages ─────────────────────────────────────────────────

    async def _on_incoming(self, event) -> None:
        msg = event.message
        client = event.client
        if msg is None or not event.is_private:
            return
        if client is None or not client.is_connected():
            return
        ctype = _content_type(msg)
        if ctype is None:
            return
        # Nothing enables this type anywhere: skip the entity lookup.
        if not (self._global[ctype] or any(o.get(ctype) for o in self._bots.values())):
            return

        try:
            bot = await event.get_chat()  # private chat: the sender
        except Exception as exc:
            self._log_warning("[Account%d] get_chat failed: %s", self.cfg.index, exc)
            return
        if not (isinstance(bot, User) and bot.bot) or not self._effective(bot.id)[ctype]:
            return

        if ctype in ("txt", "link"):
            self._spawn(self._send_text(client, bot.id, event.chat_id, msg, ctype))
            return

        queue = self._queues.setdefault(bot.id, [])
        if any(queued.id == msg.id for queued, _ in queue):
            return
        queue.append((msg, ctype))

        timer = self._timers.pop(bot.id, None)
        if timer:
            timer.cancel()
        if len(queue) >= _ALBUM_MAX:
            self._spawn(self._send_media(client, bot.id, event.chat_id, self._queues.pop(bot.id)))
        else:
            self._timers[bot.id] = self._spawn(self._debounce(client, bot.id, event.chat_id))

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _debounce(self, client: TelegramClient, bot_id: int, chat_id: int) -> None:
        await asyncio.sleep(_GROUP_DELAY)
        # Still the current timer: a cancelled one never gets this far.
        self._timers.pop(bot_id, None)
        await self._send_media(client, bot_id, chat_id, self._queues.pop(bot_id, []))

    # ── Loop protection ───────────────────────────────────────────────────

    def _is_duplicate(self, bot_id: int, fingerprint) -> bool:
        recent = self._recent.setdefault(bot_id, deque())
        now = time.monotonic()
        while recent and now - recent[0][0] > _DUPLICATE_WINDOW:
            recent.popleft()
        return any(seen == fingerprint for _, seen in recent)

    def _remember(self, bot_id: int, fingerprint) -> None:
        self._recent.setdefault(bot_id, deque()).append((time.monotonic(), fingerprint))

    async def _allow_send(self, client: TelegramClient, bot_id: int) -> bool:
        now = time.monotonic()
        if now < self._paused.get(bot_id, 0):
            return False
        sends = self._sends.setdefault(bot_id, deque())
        while sends and now - sends[0] > _RATE_WINDOW:
            sends.popleft()
        if len(sends) < _RATE_LIMIT:
            sends.append(now)
            return True

        self._paused[bot_id] = now + _PAUSE_SECONDS
        sends.clear()
        self._log_warning("[Account%d] Loop guard: bot %d paused.", self.cfg.index, bot_id)
        try:
            await client.send_message(
                "me",
                f"⚠️ فوروارد خودکار برای بات `{bot_id}` به دلیل احتمال حلقه "
                f"{int(_PAUSE_SECONDS // 60)} دقیقه متوقف شد.",
            )
        except Exception as exc:
            self._log_warning("Loop guard notice failed: %s", exc)
        return False

    # ── Sending ───────────────────────────────────────────────────────────

    async def _with_flood_retry(self, send) -> None:
        """Await ``send()``, sleeping through flood waits. Other errors propagate."""
        for attempt in range(_FLOOD_RETRIES + 1):
            try:
                await send()
                return
            except FLOOD_ERRORS as exc:
                wait = flood_seconds(exc)
                if attempt == _FLOOD_RETRIES or wait > _MAX_FLOOD_WAIT:
                    raise
                self._log_warning("[Account%d] FloodWait %ss, retrying.", self.cfg.index, wait)
                await asyncio.sleep(wait + 1)

    async def _send_text(self, client, bot_id: int, chat_id: int, msg, ctype: str) -> None:
        async with self._locks.setdefault(bot_id, asyncio.Lock()):
            if not self._effective(bot_id)[ctype]:
                return
            fingerprint = (msg.message, str(msg.entities or []))
            if self._is_duplicate(bot_id, fingerprint):
                self._log_debug("[Account%d] Repeated text from bot %d skipped.", self.cfg.index, bot_id)
                return
            if not await self._allow_send(client, bot_id):
                return
            # Remembered before sending: an echo can arrive during the await.
            self._remember(bot_id, fingerprint)
            try:
                await self._with_flood_retry(lambda: client.send_message(
                    chat_id,
                    msg.message,
                    parse_mode=None,
                    formatting_entities=msg.entities or [],
                    link_preview=isinstance(msg.media, MessageMediaWebPage),
                ))
            except Exception as exc:
                self._log_error("[Account%d] %s forward error: %s", self.cfg.index, ctype, exc)
                return
            await safe_delete(client, chat_id, msg.id)

    async def _send_media(self, client, bot_id: int, chat_id: int, items: list) -> None:
        """Send queued media in arrival order, grouping compatible neighbours."""
        async with self._locks.setdefault(bot_id, asyncio.Lock()):
            settings = self._effective(bot_id)
            groups: list[tuple[str | None, list]] = []
            for msg, ctype in items:
                if not settings[ctype]:
                    continue
                fingerprint = _fingerprint(msg.media)
                if self._is_duplicate(bot_id, fingerprint):
                    continue
                self._remember(bot_id, fingerprint)
                kind = _album_kind(msg.media)
                if kind and groups and groups[-1][0] == kind and len(groups[-1][1]) < _ALBUM_MAX:
                    groups[-1][1].append(msg)
                else:
                    groups.append((kind, [msg]))

            for _, batch in groups:
                if not await self._allow_send(client, bot_id):
                    return
                await self._send_group(client, bot_id, chat_id, batch, settings["caption"])

    async def _send_group(self, client, bot_id: int, chat_id: int, batch: list, captions: bool) -> None:
        async def send(messages: list) -> None:
            text = [(m.message or "") if captions else "" for m in messages]
            entities = [list(m.entities or []) if captions else [] for m in messages]
            single = len(messages) == 1
            await self._with_flood_retry(lambda: client.send_file(
                chat_id,
                messages[0].media if single else [m.media for m in messages],
                caption=text[0] if single else list(text),
                parse_mode=None,
                formatting_entities=entities[0] if single else list(entities),
            ))

        sent: list[int] = []
        try:
            await send(batch)
            sent = [m.id for m in batch]
        except FLOOD_ERRORS as exc:
            # One-by-one would only add requests to a rate limit.
            self._log_error("[Account%d] Giving up on flood wait (bot %d): %s", self.cfg.index, bot_id, exc)
        except (OSError, tl_errors.ServerError) as exc:
            # The album may have arrived; resending could duplicate it.
            self._log_error("[Account%d] Send interrupted (bot %d): %s", self.cfg.index, bot_id, exc)
        except Exception as exc:
            self._log_error("[Account%d] Send failed (bot %d): %s", self.cfg.index, bot_id, exc)
            for msg in batch if len(batch) > 1 else []:
                try:
                    await send([msg])
                    sent.append(msg.id)
                except FLOOD_ERRORS:
                    break
                except Exception as exc2:
                    self._log_error("[Account%d] Send failed for msg %d: %s", self.cfg.index, msg.id, exc2)
        if sent:
            await safe_delete(client, chat_id, sent)

    # ── Commands ──────────────────────────────────────────────────────────

    async def _on_command(self, event) -> None:
        parts = (event.raw_text or "").split()
        words = [p.lower() for p in parts]
        if words in (["forward", "status"], ["autofor", "status"]):
            if await self._is_saved_messages(event):
                await self._cmd_status(event)
            return
        if not words or words[0] != "autofor":
            return

        args = words[1:]
        if args != ["reset"]:
            error = None
            if len(args) != 2:
                error = (
                    "❌ فرمت نادرست.\n"
                    "• `autofor <type> <on/off>`\n"
                    "• `autofor status`\n"
                    "• `autofor reset`\n"
                    f"type: {_TYPE_LIST}"
                )
            elif args[0] not in _DEFAULT and args[0] != "all":
                error = f"❌ نوع نامعتبر: `{args[0]}`\nمقادیر مجاز: {_TYPE_LIST}"
            elif args[1] not in ("on", "off"):
                error = "❌ عمل نامعتبر. از `on` یا `off` استفاده کنید."
            if error:
                await self._safe_edit(event, error)
                return

        if await self._is_saved_messages(event):
            if args == ["reset"]:
                await self._safe_edit(event, "ℹ️ `autofor reset` فقط در چت یک بات کار می‌کند.")
                return
            bot = None
        else:
            bot = await event.get_chat()
            if not (isinstance(bot, User) and bot.bot):
                return
        await self._apply(event, bot, args)

    async def _apply(self, event, bot: User | None, args: list[str]) -> None:
        """Change global (bot is None) or per-bot settings and report them."""
        if bot is None:
            self._paused.clear()
        else:
            self._paused.pop(bot.id, None)

        if args == ["reset"]:
            self._bots.pop(bot.id, None)
            title = "✅ این بات دوباره از تنظیمات کلی پیروی می‌کند."
        else:
            ftype, action = args
            types = _ALL_CONTENT_TYPES if ftype == "all" else (ftype,)
            target = self._global if bot is None else self._bots.setdefault(bot.id, {})
            for key in types:
                target[key] = action == "on"
            label = "همه انواع (به جز caption)" if ftype == "all" else f"`{ftype}`"
            scope = "کلی" if bot is None else f"برای {self._bot_name(bot, bot.id)}"
            title = f"✅ Auto-forward {label} {scope} **{'فعال' if action == 'on' else 'غیرفعال'}** شد."

        note = "" if self._save() else _NOT_SAVED
        if bot is None:
            settings, overrides = self._global, {}
        else:
            settings, overrides = self._effective(bot.id), self._bots.get(bot.id, {})
        lines = [title + note, "", "**وضعیت فعلی:**"]
        lines += [f"  • {'✏️ ' if k in overrides else ''}`{k}`: {_flag(v)}" for k, v in settings.items()]
        await self._safe_edit(event, "\n".join(lines), parse_mode="Markdown")

    @staticmethod
    def _bot_name(entity, bot_id: int) -> str:
        username = getattr(entity, "username", None)
        return f"@{username}" if username else str(bot_id)

    async def _cmd_status(self, event) -> None:
        lines = ["📊 **Auto-Forward Status:**", "\n**تنظیمات کلی:**"]
        lines += [f"  • `{k}`: {_flag(v)}" for k, v in self._global.items()]

        if self._bots:
            lines.append("\n**تنظیمات بات‌ها (ادغام‌شده با کلی):**")
            for bot_id, overrides in list(self._bots.items()):
                try:
                    entity = await event.client.get_entity(bot_id)
                except Exception:
                    entity = None
                lines.append(f"\n**{self._bot_name(entity, bot_id)}:**")
                lines += [
                    f"  • {'✏️ ' if k in overrides else ''}`{k}`: {_flag(v)}"
                    for k, v in self._effective(bot_id).items()
                    if v or k in overrides
                ]
            lines.append("\n_✏️ = تنظیم مخصوص این بات (override)_")
        else:
            lines.append("\n_همه بات‌ها از تنظیمات کلی پیروی می‌کنند._")

        if self._queues:
            lines.append("\n**Queue های فعال:**")
            lines += [f"  • Bot `{b}`: {len(q)} پیام در صف" for b, q in self._queues.items()]

        chunks = [""]
        for line in lines:
            if chunks[-1] and len(chunks[-1]) + len(line) >= _STATUS_CHUNK:
                chunks.append("")
            chunks[-1] += line + "\n"
        await self._safe_edit(event, chunks[0], parse_mode="Markdown")
        for chunk in chunks[1:]:
            await event.respond(chunk, parse_mode="Markdown")
