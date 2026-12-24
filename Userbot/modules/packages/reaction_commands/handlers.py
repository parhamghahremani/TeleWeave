"""
Userbot/modules/packages/reaction_commands/handlers.py
═════════════════════════════════════════════════════════════════
The ReactionCommands module class — the funnel and the commands.

A reaction update passes these gates before a command runs:

1. the module is ready (catch-up wave is over);
2. the snapshot is complete (``min`` updates omit your own reaction);
3. it contains a reaction of yours that was not there before;
4. that reaction is recent and mapped to a command;
5. the chat kind is in the active scope;
6. the same trigger has not just fired (cooldown).

The reaction state is persisted, so a restart does not run old
reactions again.
═════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import asyncio
import shutil
import time
from datetime import datetime

from telethon import TelegramClient, events
from telethon import utils as telethon_utils
from telethon.tl.types import (
    MessageEntityCustomEmoji,
    MessageReactions,
    PeerChannel,
    PeerChat,
    PeerUser,
    ReactionEmoji,
    UpdateEditMessage,
    UpdateMessageReactions,
)

from Userbot.core.context import ModuleContext
from Userbot.core.exceptions import LoaderNotFoundError
from Userbot.helpers.utils import read_json_file, write_json_file_atomic
from Userbot.modules._infra.base import Module
from Userbot.modules._infra.bridge import MockEvent
from Userbot.modules.packages.reaction_commands.commands import (
    COMMANDS,
    is_valid_command,
    normalize_emoji,
)
from Userbot.modules.packages.reaction_commands.const import (
    _HEARTBEAT_INTERVAL_SECONDS,
    _MAX_TRACKED_COOLDOWNS,
    _MAX_TRACKED_MESSAGES,
    _REACTION_COOLDOWN_SECONDS,
    _STALE_REACTION_MARGIN_SECONDS,
)
from Userbot.modules.packages.reaction_commands.scope import (
    DEFAULT_SCOPES,
    VALID_SCOPES,
    format_scope_lines,
    read_scope_file,
    write_scope_file,
)

_DEFAULT_REACTIONS = {"👌": "clear txt", "👍": "join"}
_SAVE_FAILED = "❌ خطا در ذخیره تنظیمات."


def _own_reactions(reactions: MessageReactions) -> dict[str, datetime | None]:
    """
    Your emoji reactions in a complete snapshot, with the time each was
    added when Telegram includes it.

    ``results[].chosen_order`` marks your own reactions even where the
    list of reactors is hidden; ``recent_reactions[].my`` adds the date.
    """
    own: dict[str, datetime | None] = {}
    for result in reactions.results or []:
        if result.chosen_order is not None and isinstance(result.reaction, ReactionEmoji):
            own[normalize_emoji(result.reaction.emoticon)] = None
    for recent in reactions.recent_reactions or []:
        if recent.my and isinstance(recent.reaction, ReactionEmoji):
            own[normalize_emoji(recent.reaction.emoticon)] = recent.date
    return own


# ── Module ────────────────────────────────────────────────────────────────────

class ReactionCommands(Module):
    """Execute commands via emoji reactions (no polling)."""

    name = "reaction_commands"
    category = "reaction"
    desc = "دستورات با ری‌اکشن"

    def __init__(self, context: ModuleContext) -> None:
        super().__init__(context)
        self._settings_file = self.cfg.settings_dir / "reactions.json"
        self._scope_settings_file = self.cfg.settings_dir / "reaction_scope.json"
        self._state_file = self.cfg.settings_dir / "reaction_state.json"

        self._reactions: dict[str, str] = {}
        self._active_scopes: set[str] = set(DEFAULT_SCOPES)
        # Files that exist but could not be read: backed up before overwriting.
        self._unreadable: set = set()

        # (chat_id, msg_id) -> your reactions as of the last snapshot.
        self._active_reactions: dict[tuple[int, int], frozenset[str]] = {}

        # (chat_id, msg_id, emoji) -> time.monotonic() of the last execution.
        self._last_fired: dict[tuple[int, int, str], float] = {}
        # Reactions added before this moment are never executed.
        self._started_at = time.time()

        self._channel_megagroup_cache: dict[int, bool] = {}
        self._peer_is_bot_cache: dict[int, bool] = {}

        self._client: TelegramClient | None = None

        # Post-Startup Flag: only process reactions after module is fully ready
        self._is_ready: bool = False
        self._last_event_at: float | None = None

        self._ready_task: asyncio.Task | None = None
        self._heartbeat_task: asyncio.Task | None = None

    def setup(self, client: TelegramClient) -> None:
        self._client = client

        # A failing file must not stop the handlers from being registered.
        for load in (self._load_settings, self._load_scope, self._load_state):
            try:
                load()
            except Exception as exc:
                self._log_error("%s failed during setup(): %s", load.__name__, exc)

        self._add_handler(client, events.NewMessage(outgoing=True), self._on_command)
        self._add_handler(client, events.Raw(UpdateMessageReactions), self._on_reaction_update)
        self._add_handler(client, events.Raw(UpdateEditMessage), self._on_edit_update)

        self._ready_task = asyncio.create_task(
            self._set_ready(), name=f"reaction_ready_a{self.cfg.index}"
        )
        self._heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(), name=f"reaction_heartbeat_a{self.cfg.index}"
        )

        self._log_info(
            "ReactionCommands ready. %d reactions configured. Active scope: %s",
            len(self._reactions), sorted(self._active_scopes) or "none",
        )

    def teardown(self, client: TelegramClient) -> None:
        for task in (self._ready_task, self._heartbeat_task):
            if task is not None and not task.done():
                task.cancel()
        self._ready_task = self._heartbeat_task = None
        # teardown() also runs on reconnect, where this instance is reused:
        # the reaction state and peer caches are deliberately kept.
        self._is_ready = False
        self._client = None
        super().teardown(client)

    # ── Readiness and liveness ──────────────────────────────────────────────

    async def _set_ready(self) -> None:
        """Wait for the catch-up wave to pass, then enable processing."""
        await asyncio.sleep(3)
        self._is_ready = True
        self._log_info("Module marked as ready — processing new reactions.")

    async def _heartbeat_loop(self) -> None:
        """Log periodically (DEBUG) so a silent module can be told apart."""
        while True:
            await asyncio.sleep(_HEARTBEAT_INTERVAL_SECONDS)
            self._log_debug(
                "alive — %d reactions configured, ready=%s",
                len(self._reactions), self._is_ready,
            )

    def _format_liveness_line(self) -> str:
        """Readiness and last processed update, shown by `reactions`."""
        state = "✅ آماده" if self._is_ready else "⏳ در حال آماده‌سازی"
        if self._last_event_at is None:
            recency = "هنوز هیچ ری‌اکشنی پردازش نشده"
        else:
            recency = f"{time.monotonic() - self._last_event_at:.0f} ثانیه پیش"
        return f"🫀 **وضعیت ماژول:** {state} | **آخرین ری‌اکشن پردازش‌شده:** {recency}"

    # ── Files ───────────────────────────────────────────────────────────────

    def _load_settings(self) -> None:
        if not self._settings_file.exists():
            err = write_json_file_atomic(self._settings_file, _DEFAULT_REACTIONS, indent=2)
            if err is not None:
                self._log_error("Failed to create reactions.json: %s", err)
        data, err = read_json_file(self._settings_file)
        if err is not None:
            self._log_error("Failed to load reactions.json: %s", err)
            self._unreadable.add(self._settings_file)
        self._reactions = {
            normalize_emoji(str(k)): str(v) for k, v in (data or {}).items()
        }
        self._log_info("Loaded %d reaction mappings", len(self._reactions))

    def _load_scope(self) -> None:
        scopes, error = read_scope_file(self._scope_settings_file)
        if error is not None:
            self._log_error("Failed to load reaction_scope.json: %s", error)
            self._unreadable.add(self._scope_settings_file)
        elif scopes is None:
            err = write_scope_file(self._scope_settings_file, DEFAULT_SCOPES)
            if err is not None:
                self._log_error("Failed to create reaction_scope.json: %s", err)
        self._active_scopes = set(DEFAULT_SCOPES) if scopes is None else scopes

    def _backup_if_unreadable(self, path) -> bool:
        """Keep a copy of a file we could not read before replacing it."""
        if path not in self._unreadable:
            return True
        backup = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
        try:
            if path.exists():
                shutil.copy2(path, backup)
                self._log_warning("Unreadable %s backed up as %s", path.name, backup.name)
        except OSError as exc:
            self._log_error("Cannot back up %s, not overwriting it: %s", path.name, exc)
            return False
        self._unreadable.discard(path)
        return True

    def _save_settings(self, reactions: dict[str, str]) -> bool:
        """Persist *reactions*; memory changes only if the write succeeded."""
        if not self._backup_if_unreadable(self._settings_file):
            return False
        err = write_json_file_atomic(self._settings_file, reactions, indent=2)
        if err is not None:
            self._log_error("Failed to save reactions.json: %s", err)
            return False
        self._reactions = reactions
        return True

    def _save_scope(self, scopes: set[str]) -> bool:
        if not self._backup_if_unreadable(self._scope_settings_file):
            return False
        err = write_scope_file(self._scope_settings_file, scopes)
        if err is not None:
            self._log_error("Failed to save reaction_scope.json: %s", err)
            return False
        self._active_scopes = scopes
        return True

    def _load_state(self) -> None:
        data, err = read_json_file(self._state_file)
        if err is not None:
            self._log_warning("Ignoring unreadable reaction_state.json: %s", err)
            return
        for raw_key, emojis in (data or {}).items():
            chat_id, msg_id = raw_key.split(":")
            # State already in memory (reconnect) is newer than the file.
            self._active_reactions.setdefault((int(chat_id), int(msg_id)), frozenset(emojis))

    def _save_state(self) -> None:
        data = {f"{c}:{m}": sorted(e) for (c, m), e in self._active_reactions.items()}
        err = write_json_file_atomic(self._state_file, data)
        if err is not None:
            self._log_warning("Failed to save reaction_state.json: %s", err)

    # ── Command handler ───────────────────────────────────────────────────

    async def _on_command(self, event) -> None:
        text = (event.raw_text or "").strip()
        parts = text.split(maxsplit=1)

        if not parts:
            return

        cmd = parts[0].lower()

        if cmd in ("reactions", "reaction", ".reaction_scope"):
            if not await self._is_saved_messages(event):
                return

        if cmd == "reactions":
            await self._cmd_list(event)
        elif cmd == "reaction":
            if len(parts) > 1:
                subcmd = parts[1].split(maxsplit=1)
                if subcmd[0].lower() == "add" and len(subcmd) > 1:
                    await self._cmd_add(event, subcmd[1])
                elif subcmd[0].lower() == "remove" and len(subcmd) > 1:
                    await self._cmd_remove(event, subcmd[1].strip())
                elif subcmd[0].lower() == "clear":
                    await self._cmd_clear(event)
                else:
                    await self._cmd_usage(event)
            else:
                await self._cmd_usage(event)
        elif cmd == ".reaction_scope":
            arg = parts[1].strip() if len(parts) > 1 else ""
            await self._cmd_scope(event, arg)

    async def _cmd_usage(self, event) -> None:
        """Show the reaction-command usage (a bare or malformed `reaction`)."""
        await self._safe_edit(
            event,
            "❌ **استفاده:**\n"
            "• `reactions` | لیست reaction های فعال\n"
            "• `reaction add <emoji> <command>` | افزودن mapping\n"
            "• `reaction remove <emoji>` | حذف یک mapping\n"
            "• `reaction clear` | حذف همه mapping ها\n"
            "• `.reaction_scope` | نمایش/تغییر محدوده فعال\n"
        )

    async def _cmd_list(self, event) -> None:
        liveness = self._format_liveness_line()

        if not self._reactions:
            await self._safe_edit(
                event,
                "ℹ️ هیچ reaction ای تنظیم نشده است.\n\n"
                "**نحوه استفاده:**\n"
                "`reaction add 👌 clear txt`\n"
                "`reaction add 👍 join`\n\n"
                f"{liveness}"
            )
            return

        lines = ["📋 **لیست Reaction های فعال:**\n"]
        for emoji, command in sorted(self._reactions.items()):
            lines.append(f"• `{emoji}` → `{command}`")

        lines.append(f"\n📊 **تعداد:** {len(self._reactions)} reaction")
        lines.append("\n💡 **نحوه استفاده:** روی یک پیام react کنید، دستور اجرا می‌شود.")
        lines.append(f"\n{liveness}")

        await self._safe_edit(event, "\n".join(lines))

    async def _cmd_add(self, event, args: str) -> None:
        parts = args.split(maxsplit=1)

        if len(parts) < 2:
            await self._safe_edit(
                event,
                "❌ **فرمت نادرست**\n\n"
                "**استفاده:** `reaction add <emoji> <command>`\n"
                "**مثال:** `reaction add 👍 join`"
            )
            return

        emoji = normalize_emoji(parts[0])
        command = parts[1].strip()
        entities = getattr(event.message, "entities", None) or []

        if any(isinstance(e, MessageEntityCustomEmoji) for e in entities):
            await self._safe_edit(event, "❌ ایموجی سفارشی (Premium) پشتیبانی نمی‌شود.")
            return

        if not emoji or emoji.isascii():
            await self._safe_edit(event, f"❌ `{parts[0]}` یک ایموجی نیست.")
            return

        if not is_valid_command(command):
            await self._safe_edit(
                event,
                f"❌ دستور نامعتبر: `{command}`\n\n"
                f"**دستورهای قابل استفاده:** {', '.join(f'`{c}`' for c in COMMANDS)}"
            )
            return

        if self._save_settings({**self._reactions, emoji: command}):
            await self._safe_edit(
                event,
                f"✅ **Reaction اضافه شد!**\n\n"
                f"• `{emoji}` → `{command}`\n\n"
                f"💡 حالا روی هر پیامی که `{emoji}` react کنید، `{command}` اجرا می‌شود."
            )
        else:
            await self._safe_edit(event, _SAVE_FAILED)

    async def _cmd_remove(self, event, emoji: str) -> None:
        emoji = normalize_emoji(emoji)
        if emoji not in self._reactions:
            await self._safe_edit(
                event,
                f"❌ Reaction `{emoji}` یافت نشد.\n\n"
                f"برای دیدن لیست: `reactions`"
            )
            return

        remaining = dict(self._reactions)
        command = remaining.pop(emoji)

        if self._save_settings(remaining):
            await self._safe_edit(
                event,
                f"✅ **Reaction حذف شد!**\n\n"
                f"• `{emoji}` → `{command}`"
            )
        else:
            await self._safe_edit(event, _SAVE_FAILED)

    async def _cmd_clear(self, event) -> None:
        # An unreadable file also shows as empty; `clear` may still reset it.
        if not self._reactions and self._settings_file not in self._unreadable:
            await self._safe_edit(event, "ℹ️ هیچ reaction ای برای حذف وجود ندارد.")
            return

        count = len(self._reactions)

        if self._save_settings({}):
            await self._safe_edit(
                event,
                f"✅ **همه reaction ها پاک شدند!**\n\n"
                f"📊 تعداد حذف‌شده: {count}"
            )
        else:
            await self._safe_edit(event, _SAVE_FAILED)

    async def _cmd_scope(self, event, arg: str) -> None:
        """
        `.reaction_scope`            — show currently active chat types.
        `.reaction_scope <value>`    — toggle one of private/bot/group/channel
                                        on or off (add if absent, remove if
                                        present — so running the same command
                                        twice is a clean on/off switch).
        `.reaction_scope all`        — activate every chat type.
        `.reaction_scope none`       — deactivate every chat type.
        """
        if not arg:
            await self._safe_edit(
                event,
                "📋 **Scope فعال ری‌اکشن‌ها:**\n\n"
                f"{format_scope_lines(self._active_scopes)}\n\n"
                "💡 برای تغییر: `.reaction_scope <private|bot|group|channel|all|none>`"
            )
            return

        value = arg.lower()

        if value == "all":
            scopes = set(VALID_SCOPES)
        elif value == "none":
            scopes = set()
        elif value in VALID_SCOPES:
            scopes = self._active_scopes ^ {value}
        else:
            await self._safe_edit(
                event,
                f"❌ مقدار نامعتبر: `{arg}`\n\n"
                "**مقادیر مجاز:** `private`, `bot`, `group`, `channel`, `all`, `none`"
            )
            return

        if self._save_scope(scopes):
            await self._safe_edit(
                event,
                "✅ **Scope به‌روزرسانی شد!**\n\n"
                f"{format_scope_lines(self._active_scopes)}"
            )
        else:
            await self._safe_edit(event, _SAVE_FAILED)

    # ── Peer classification ───────────────────────────────────────────────

    async def _classify_peer(self, peer_id, client: TelegramClient) -> str:
        """
        "private", "bot", "group" (basic group or supergroup), "channel"
        (broadcast), or "" for an unknown peer type. Failed lookups are
        not cached and fall back to "private" / "channel".
        """
        if isinstance(peer_id, PeerUser):
            user_id = peer_id.user_id
            is_bot = self._peer_is_bot_cache.get(user_id)
            if is_bot is None:
                try:
                    entity = await client.get_entity(user_id)
                    is_bot = bool(getattr(entity, 'bot', False))
                except Exception:
                    return "private"  # safer default; not cached (retry next time)
                self._peer_is_bot_cache[user_id] = is_bot
            return "bot" if is_bot else "private"

        elif isinstance(peer_id, PeerChat):
            return "group"

        elif isinstance(peer_id, PeerChannel):
            channel_id = peer_id.channel_id
            is_megagroup = self._channel_megagroup_cache.get(channel_id)
            if is_megagroup is None:
                try:
                    entity = await client.get_entity(peer_id)
                    is_megagroup = bool(getattr(entity, 'megagroup', False))
                except Exception:
                    return "channel"  # safer/off-by-default guess; not cached
                self._channel_megagroup_cache[channel_id] = is_megagroup
            return "group" if is_megagroup else "channel"

        return ""

    # ── Update routes ─────────────────────────────────────────────────────

    async def _on_reaction_update(self, update) -> None:
        """UpdateMessageReactions — the primary route."""
        # Telethon hides handler exceptions by default, so log them here.
        try:
            await self._process_reaction_update(
                telethon_utils.get_peer_id(update.peer), update.peer,
                update.msg_id, update.reactions,
            )
        except Exception as exc:
            self._log_error("Unhandled error in _on_reaction_update: %s", exc)

    async def _on_edit_update(self, update) -> None:
        """UpdateEditMessage — Telegram sometimes reports reactions this way."""
        try:
            message = update.message
            reactions = getattr(message, "reactions", None)
            if reactions is not None:
                await self._process_reaction_update(
                    telethon_utils.get_peer_id(message.peer_id), message.peer_id,
                    message.id, reactions,
                )
        except Exception as exc:
            self._log_error("Unhandled error in _on_edit_update: %s", exc)

    # ── Funnel ────────────────────────────────────────────────────────────

    async def _process_reaction_update(self, chat_id: int, peer, msg_id: int, reactions) -> None:
        client = self._client
        if not self._is_ready or client is None:
            return

        # A `min` snapshot lacks your own reaction: it says nothing about it.
        if not isinstance(reactions, MessageReactions) or reactions.min:
            return

        self._last_event_at = time.monotonic()

        # State is updated before any await, so two updates for one change
        # cannot both see it as new.
        own = _own_reactions(reactions)
        key = (chat_id, msg_id)
        newly_added = own.keys() - self._active_reactions.get(key, frozenset())
        self._remember_reaction_state(key, frozenset(own))

        triggers = []
        for emoji in newly_added:
            if emoji not in self._reactions:
                continue
            added = own[emoji]
            if added is not None and added.timestamp() < self._started_at - _STALE_REACTION_MARGIN_SECONDS:
                self._log_debug("Old reaction ignored: chat=%d, msg=%d", chat_id, msg_id)
                continue
            triggers.append(emoji)
        if not triggers:
            return

        chat_kind = await self._classify_peer(peer, client)
        if chat_kind not in self._active_scopes:
            return

        for emoji in triggers:
            command = self._reactions.get(emoji)
            if command is None:
                continue

            cooldown_key = (chat_id, msg_id, emoji)
            now = time.monotonic()
            last = self._last_fired.get(cooldown_key)
            if last is not None and now - last < _REACTION_COOLDOWN_SECONDS:
                self._log_debug("Cooldown active: emoji=%s, chat=%d, msg=%d", emoji, chat_id, msg_id)
                continue
            self._remember_last_fired(cooldown_key, now)

            self._log_debug(
                "Reaction detected: emoji=%s, chat=%d, msg=%d, action=%s, chat_kind=%s",
                emoji, chat_id, msg_id, command, chat_kind,
            )

            try:
                await self._execute_command_directly(chat_id, msg_id, command, chat_kind)
            except Exception as exc:
                self._log_error("Failed to execute command: %s", exc)

    def _remember_reaction_state(self, key: tuple[int, int], emojis: frozenset[str]) -> None:
        """Store (or forget, when empty) your reactions on a message and persist."""
        if self._active_reactions.get(key, frozenset()) == emojis:
            return
        if emojis:
            self._active_reactions[key] = emojis
            if len(self._active_reactions) > _MAX_TRACKED_MESSAGES:
                overflow = len(self._active_reactions) - _MAX_TRACKED_MESSAGES // 2
                for old_key in list(self._active_reactions)[:overflow]:
                    del self._active_reactions[old_key]
        else:
            del self._active_reactions[key]
        self._save_state()

    def _remember_last_fired(self, key: tuple[int, int, str], when: float) -> None:
        self._last_fired[key] = when
        if len(self._last_fired) > _MAX_TRACKED_COOLDOWNS:
            overflow = len(self._last_fired) - _MAX_TRACKED_COOLDOWNS // 2
            for old_key in list(self._last_fired)[:overflow]:
                del self._last_fired[old_key]

    # ── Direct command execution ──────────────────────────────────────────

    async def _execute_command_directly(
        self, chat_id: int, target_msg_id: int, command_text: str, chat_kind: str,
    ) -> None:
        """
        Call the target module's handler with a MockEvent.

        If that is impossible, a notice goes to Saved Messages. The command
        is never posted to the chat: a client's own sent messages are not
        delivered to its handlers, so it would not run.
        """
        try:
            loader = self.context.loader_registry.get(self.cfg.index)
        except LoaderNotFoundError:
            self._log_warning(
                "No loader registered for account #%d — cannot execute '%s'.",
                self.cfg.index, command_text,
            )
            return

        client = loader.client

        if not client or not client.is_connected():
            self._log_warning("Client not connected")
            return

        parts = command_text.split()
        if not parts:
            return

        target = COMMANDS.get(parts[0].lower())
        instance = loader.get_module(target.module) if target else None
        if instance is None:
            await self._notify_not_executed(
                client, command_text, "دستور پشتیبانی نمی‌شود یا ماژول آن غیرفعال است."
            )
            return

        try:
            message = None
            if target.needs_message:
                message = await client.get_messages(chat_id, ids=target_msg_id)
                if message is None:
                    await self._notify_not_executed(
                        client, command_text, "پیام ری‌اکشن‌خورده در دسترس نیست."
                    )
                    return
            event = MockEvent(
                client, chat_id, target_msg_id, command_text,
                target_msg=message, is_private=chat_kind in ("private", "bot"),
            )
            await getattr(instance, target.method)(event)
        except Exception as exc:
            self._log_error("Direct %s invocation failed: %s", target.module, exc)
            await self._notify_not_executed(client, command_text, "اجرا با خطا مواجه شد (جزئیات در لاگ).")

    async def _notify_not_executed(self, client: TelegramClient, command_text: str, reason: str) -> None:
        self._log_warning("Reaction command not executed: '%s'", command_text)
        try:
            await client.send_message("me", f"⚠️ دستور ری‌اکشن اجرا نشد: `{command_text}`\n{reason}")
        except Exception as exc:
            self._log_error("Failed to send notice: %s", exc)
