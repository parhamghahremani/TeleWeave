"""
Userbot/modules/packages/auto_clearer/handlers.py
═════════════════════════════════════════════════════════════════
The AutoClearer module class — the auto-delete filter and the commands.

Settings precedence: the global settings apply to every bot, except for
the types a bot explicitly overrides. An override stays until
``autoclear reset`` is used in that bot's chat.

The type filters and scope rules live in ``filters.py``, the help texts
and metadata in ``info.py``.
═════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import asyncio
import shutil
import time

from telethon import TelegramClient, events
from telethon.tl.types import User
from telethon.utils import get_display_name

from Userbot.core.context import ModuleContext
from Userbot.helpers.utils import (
    FILTER_TYPES,
    FLOOD_ERRORS,
    MESSAGE_TYPES,
    batch_delete,
    classify_message,
    flood_seconds,
    read_json_file,
    safe_delete,
    write_json_file_atomic,
)
from Userbot.modules._infra.base import Module
from Userbot.modules.packages.auto_clearer.filters import (
    _DEFAULT,
    _SCOPES,
    _default_entry,
    _matching_filter,
)

_SETTINGS_VERSION = 2
_ENTITY_TTL = 3600.0          # successful entity lookups
_ENTITY_FAIL_TTL = 60.0       # failed lookups
_SCAN_FLOOD_RETRIES = 3
_STATUS_CHUNK = 3500

_TYPE_LIST = "`file`, `vid`, `pic`, `link`, `txt`, `media`, `other`"
_TYPE_LABELS = {
    "file":  "فایل",
    "vid":   "ویدیو",
    "pic":   "عکس",
    "link":  "لینک",
    "txt":   "متن",
    "media": "رسانه (عکس+ویدیو+فایل)",
    "other": "سایر (استیکر/ویس/نظرسنجی/...)",
}
_SCOPE_LABELS = {1: "بات", 2: "شما", 3: "هر دو"}
_NOT_SAVED = "\n⚠️ تنظیم روی دیسک ذخیره نشد و بعد از راه‌اندازی مجدد از بین می‌رود."


def _is_command(text: str) -> bool:
    parts = text.split(maxsplit=1)
    return bool(parts) and parts[0].lower() == "autoclear"


def _parse_entry(raw) -> dict:
    """Validate one stored setting. Anything doubtful disables the filter."""
    if not isinstance(raw, dict):
        raise ValueError(f"setting is not an object: {raw!r}")
    scope = raw.get("scope", 3)
    valid = type(scope) is int and scope in _SCOPES
    return {
        "state": raw.get("state") is True and valid,
        "scope": scope if valid else 3,
    }


class AutoClearer(Module):
    def __init__(self, context: ModuleContext) -> None:
        super().__init__(context)
        self._global: dict[str, dict] = _default_entry()
        # bot id -> only the types explicitly set for that bot
        self._bots: dict[int, dict[str, dict]] = {}
        # chat id -> (entity or None, expiry)
        self._cache: dict[int, tuple[object, float]] = {}
        # (bot id, or None for a global sweep; type) -> running sweep
        self._sweeps: dict[tuple[int | None, str], asyncio.Task] = {}
        self._save_blocked = False
        self._settings_file = self.cfg.settings_dir / "autoclear.json"

    def setup(self, client: TelegramClient) -> None:
        self._load()
        self._add_handler(client, events.NewMessage(), self._on_message)
        self._add_handler(client, events.NewMessage(outgoing=True), self._on_command)
        self._log_info("AutoClearer ready.")

    def teardown(self, client: TelegramClient) -> None:
        for task in self._sweeps.values():
            task.cancel()
        self._sweeps.clear()
        self._cache.clear()
        super().teardown(client)

    # ── Settings ──────────────────────────────────────────────────────────

    def _load(self) -> None:
        self._global, self._bots = _default_entry(), {}
        self._save_blocked = False
        data, err = read_json_file(self._settings_file)
        if err is None and data is not None:
            try:
                self._apply_data(data)
                return
            except Exception as exc:
                err = exc
        if err is not None:
            self._log_error("AutoClearer load error: %s", err)
            self._backup_settings()

    def _apply_data(self, data: dict) -> None:
        """Parse *data* completely before replacing the current settings."""
        stored_global = data.get("global", {})
        settings = _default_entry()
        for ftype in _DEFAULT:
            if ftype in stored_global:
                settings[ftype] = _parse_entry(stored_global[ftype])

        legacy = data.get("version") != _SETTINGS_VERSION
        bots: dict[int, dict[str, dict]] = {}
        for bot_id, stored in data.get("bots", {}).items():
            entry = {
                ftype: _parse_entry(stored[ftype])
                for ftype in _DEFAULT if ftype in stored
            }
            if legacy:
                # Old files could hold full snapshots: there, only values
                # that differ from the global are real overrides.
                entry = {k: v for k, v in entry.items() if v != settings[k]}
            if entry:
                bots[int(bot_id)] = entry

        self._global, self._bots = settings, bots
        if legacy:
            self._log_info("Settings migrated to version %d.", _SETTINGS_VERSION)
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
            self._log_error("AutoClearer save error: %s", err)
        return err is None

    def _effective(self, bot_id: int) -> dict[str, dict]:
        """The global settings with this bot's overrides layered on top."""
        return {**self._global, **self._bots.get(bot_id, {})}

    def _any_filter_active(self) -> bool:
        return any(
            cfg["state"]
            for settings in (self._global, *self._bots.values())
            for cfg in settings.values()
        )

    # ── Entities ──────────────────────────────────────────────────────────

    async def _get_entity(self, client: TelegramClient, chat_id: int):
        """Cached ``get_entity``; returns None if the lookup fails."""
        now = time.monotonic()
        cached = self._cache.get(chat_id)
        if cached and now < cached[1]:
            return cached[0]
        try:
            entity, ttl = await client.get_entity(chat_id), _ENTITY_TTL
        except Exception as exc:
            self._log_debug("get_entity(%s) failed: %s", chat_id, exc)
            entity, ttl = None, _ENTITY_FAIL_TTL
        self._cache[chat_id] = (entity, now + ttl)
        return entity

    # ── Auto-delete on new messages ───────────────────────────────────────

    async def _on_message(self, event) -> None:
        msg = event.message
        # Bot chats are always private chats.
        if msg is None or not event.is_private or not self._any_filter_active():
            return
        if getattr(msg, "pinned", False):
            return
        # The command message must survive long enough to show its reply.
        if msg.out and _is_command(msg.message or ""):
            return

        bot = await self._get_entity(event.client, event.chat_id)
        if not (isinstance(bot, User) and bot.bot):
            return
        if _matching_filter(classify_message(msg), msg, self._effective(bot.id)):
            await safe_delete(event.client, event.chat_id, msg.id)

    # ── Commands ──────────────────────────────────────────────────────────

    async def _on_command(self, event) -> None:
        text = (event.raw_text or "").strip()
        if not _is_command(text):
            return

        client = event.client
        me_id = await self._get_me_id(client)
        if me_id is None:
            self._log_error("Failed to resolve self ID.")
            return
        is_saved = event.chat_id == me_id
        args = [part.lower() for part in text.split()[1:]]

        if args[:1] == ["status"]:
            if is_saved:
                await self._cmd_status(event, client)
            return

        if args != ["reset"]:
            error = self._validate(args)
            if error:
                await self._safe_edit(event, error)
                return

        chat = await event.get_chat()
        if isinstance(chat, User) and chat.bot:
            if args == ["reset"]:
                await self._reset_bot(event, chat.id)
            else:
                await self._apply_bot(event, chat, args[0], args[1] == "on", int(args[2]))
        elif is_saved and args != ["reset"]:
            await self._apply_global(event, args[0], args[1] == "on", int(args[2]))
        else:
            where = "**چت یک بات**" if args == ["reset"] else "**Saved Messages** یا **چت یک بات**"
            await self._safe_edit(event, f"ℹ️ این دستور فقط در {where} قابل استفاده است.")

    @staticmethod
    def _validate(args: list[str]) -> str | None:
        """Return the error text for bad ``<type> <on/off> <scope>`` arguments."""
        if len(args) != 3:
            return (
                "❌ **فرمت نادرست.** استفاده:\n"
                "• `autoclear <type> <on/off> <1/2/3>`\n"
                "• `autoclear status`\n"
                "• `autoclear reset`\n\n"
                f"**انواع:** {_TYPE_LIST}"
            )
        ftype, action, scope = args
        if ftype not in FILTER_TYPES:
            return f"❌ نوع نامعتبر: `{ftype}`.\n**انواع مجاز:** {_TYPE_LIST}"
        if action not in ("on", "off"):
            return "❌ عمل نامعتبر. از `on` یا `off` استفاده کنید."
        if scope not in {str(s) for s in _SCOPES}:
            return "❌ scope نامعتبر. از `1` (بات)، `2` (شما)، یا `3` (هر دو) استفاده کنید."
        return None

    async def _reset_bot(self, event, bot_id: int) -> None:
        for key in [k for k in self._sweeps if k[0] == bot_id]:
            self._sweeps.pop(key).cancel()
        self._bots.pop(bot_id, None)
        note = "" if self._save() else _NOT_SAVED
        await self._safe_edit(event, "✅ این بات دوباره از تنظیمات کلی پیروی می‌کند." + note)

    async def _apply_bot(self, event, bot: User, ftype: str, state: bool, scope: int) -> None:
        self._bots.setdefault(bot.id, {})[ftype] = {"state": state, "scope": scope}
        note = "" if self._save() else _NOT_SAVED

        if not state:
            self._cancel_sweep((bot.id, ftype))
            await self._safe_edit(
                event, f"✅ Auto-clear `{ftype}` برای این بات غیرفعال شد (scope {scope})." + note
            )
            return

        await self._safe_edit(event, f"🗑️ در حال پاک کردن پیام‌های قدیمی `{ftype}` (scope {scope})...")
        await self._run_sweep(
            event,
            (bot.id, ftype),
            self._sweep_bot(event.client, bot, ftype, skip={event.id}),
            f"Auto-clear برای این بات فعال شد (scope {scope})." + note,
        )

    async def _apply_global(self, event, ftype: str, state: bool, scope: int) -> None:
        self._global[ftype] = {"state": state, "scope": scope}
        note = "" if self._save() else _NOT_SAVED

        if not state:
            self._cancel_sweep((None, ftype))
            await self._safe_edit(
                event, f"✅ Auto-clear کلی `{ftype}` غیرفعال شد (scope {scope})." + note
            )
            return

        await self._safe_edit(
            event, f"🗑️ در حال پاک کردن پیام‌های قدیمی `{ftype}` در همه بات‌ها (scope {scope})..."
        )
        await self._run_sweep(
            event,
            (None, ftype),
            self._sweep_all(event.client, ftype),
            f"Auto-clear کلی فعال شد (scope {scope})." + note,
        )

    # ── History sweeps ────────────────────────────────────────────────────

    def _cancel_sweep(self, key: tuple[int | None, str]) -> None:
        task = self._sweeps.pop(key, None)
        if task:
            task.cancel()

    async def _run_sweep(self, event, key, sweep, footer: str) -> None:
        """Run *sweep* as a cancellable task and report its result."""
        self._cancel_sweep(key)
        task = self._sweeps[key] = asyncio.create_task(sweep)
        try:
            deleted, complete = await task
            result = f"✅ `{deleted}` پیام `{key[1]}` قدیمی پاک شد."
            if not complete:
                result += "\n⚠️ اسکن کامل نشد؛ برای ادامه دستور را دوباره اجرا کنید."
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            await self._safe_edit(event, "⏹️ پاک‌سازی پیام‌های قدیمی متوقف شد.")
            return
        except Exception as exc:
            self._log_error("Sweep failed: %s", exc)
            result = "⚠️ پاک‌سازی پیام‌های قدیمی با خطا متوقف شد."
        finally:
            if self._sweeps.get(key) is task:
                del self._sweeps[key]
        await self._safe_edit(event, f"{result}\n{footer}")

    async def _sweep_all(self, client: TelegramClient, ftype: str) -> tuple[int, bool]:
        bots, complete = await self._bot_dialogs(client)
        total, scanned = 0, False
        for bot in bots:
            if not self._effective(bot.id)[ftype]["state"]:
                continue  # this bot has the type switched off
            if scanned:
                await asyncio.sleep(1.5)  # spread the burst between bots
            scanned = True
            deleted, ok = await self._sweep_bot(client, bot, ftype)
            total += deleted
            complete = complete and ok
        return total, complete

    async def _bot_dialogs(self, client: TelegramClient) -> tuple[list[User], bool]:
        bots: dict[int, User] = {}
        for attempt in range(_SCAN_FLOOD_RETRIES + 1):
            try:
                async for dialog in client.iter_dialogs():
                    entity = dialog.entity
                    if isinstance(entity, User) and entity.bot:
                        bots[entity.id] = entity
                return list(bots.values()), True
            except FLOOD_ERRORS as exc:
                if attempt == _SCAN_FLOOD_RETRIES:
                    break
                await asyncio.sleep(flood_seconds(exc))
        self._log_warning("Dialog scan stopped by repeated flood waits.")
        return list(bots.values()), False

    async def _sweep_bot(
        self, client: TelegramClient, bot: User, ftype: str, skip: set[int] = frozenset()
    ) -> tuple[int, bool]:
        """Delete matching history in one bot chat. Returns (count, complete)."""
        limit = self.context.settings.history_limit
        ids: list[int] = []
        seen, offset_id, floods, complete = 0, 0, 0, True

        while limit is None or seen < limit:
            try:
                async for msg in client.iter_messages(
                    bot,
                    limit=None if limit is None else limit - seen,
                    offset_id=offset_id,
                    wait_time=1,
                ):
                    seen += 1
                    offset_id = msg.id
                    if msg.id in skip or getattr(msg, "pinned", False):
                        continue
                    wanted = {ftype: self._effective(bot.id)[ftype]}
                    if _matching_filter(classify_message(msg), msg, wanted):
                        ids.append(msg.id)
                break
            except FLOOD_ERRORS as exc:
                floods += 1
                if floods > _SCAN_FLOOD_RETRIES:
                    complete = False
                    break
                await asyncio.sleep(flood_seconds(exc))  # then resume at offset_id
            except Exception as exc:
                self._log_error("History scan error: %s", exc)
                complete = False
                break

        # The setting may have been switched off while we were scanning.
        if not ids or not self._effective(bot.id)[ftype]["state"]:
            return 0, complete
        return await batch_delete(client, bot, ids), complete

    # ── Status display ────────────────────────────────────────────────────

    async def _cmd_status(self, event, client: TelegramClient) -> None:
        order = list(MESSAGE_TYPES)
        order.insert(order.index("pic") + 1, "media")

        def describe(ftype: str, cfg: dict) -> str:
            state = "✅ ON" if cfg["state"] else "❌ OFF"
            return (
                f"`{ftype}` ({_TYPE_LABELS.get(ftype, ftype)}): {state} "
                f"(Scope: {_SCOPE_LABELS[cfg['scope']]})"
            )

        lines = ["📊 **وضعیت Auto-Clear:**\n", "**تنظیمات کلی:**"]
        lines += [f"  • {describe(k, self._global[k])}" for k in order]

        if self._bots:
            lines.append("\n**تنظیمات مخصوص بات‌ها (ادغام‌شده با کلی):**")
            for bot_id, overrides in list(self._bots.items()):
                entity = await self._get_entity(client, bot_id)
                name = get_display_name(entity) if entity else ""
                name = name.translate(str.maketrans("", "", "[]*_`")) or f"ID {bot_id}"
                lines.append(f"  • **{name}** ([ID: {bot_id}](tg://user?id={bot_id})):")
                effective = self._effective(bot_id)
                lines += [
                    f"    - {'✏️ ' if k in overrides else ''}{describe(k, effective[k])}"
                    for k in order
                    if k in overrides or effective[k]["state"]
                ]
            lines.append("\n_✏️ = تنظیم مخصوص این بات (override)_")

        chunks = [""]
        for line in lines:
            if chunks[-1] and len(chunks[-1]) + len(line) >= _STATUS_CHUNK:
                chunks.append("")
            chunks[-1] += line + "\n"

        await self._safe_edit(event, chunks[0], parse_mode="Markdown")
        for chunk in chunks[1:]:
            await event.respond(chunk, parse_mode="Markdown")
