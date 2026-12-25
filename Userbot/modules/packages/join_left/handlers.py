"""
Userbot/modules/packages/join_left/handlers.py
════════════════════════════════════════════════════════════════
The JoinLeft module class — command dispatch and the join/left flows.

This is the behavioural core of the module. It holds the state
(settings, invite cache, pending post-join actions, folder cache) and
orchestrates the helpers in the sibling files:

- ``entities.py``   — pull chat identifiers out of a message
- ``folders.py``    — create / fill / clean the joined* folders
- ``post_join.py``  — mute and archive a freshly joined chat
- ``leave.py``      — leave everything and reset the folders
- ``const.py``      — every tunable number
- ``types.py``      — the result records
- ``info.py``       — help texts and metadata (no behaviour)

The class is deliberately the only stateful piece: every helper in
the sibling modules is a free function, so each can be read (and
tested) without instantiating the module.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import asyncio
import datetime
import math
import shutil
import time
from dataclasses import dataclass, field

from telethon import TelegramClient, errors, events
from telethon.tl.functions.messages import CheckChatInviteRequest
from telethon.tl.types import (
    Channel,
    Chat,
    ChatInviteAlready,
    DialogFilter,
    InputPeerSelf,
    ReplyInlineMarkup,
    User,
)

from Userbot.core.context import ModuleContext
from Userbot.helpers.utils import (
    flood_seconds as _flood_seconds,
)
from Userbot.helpers.utils import (
    get_inline_button_url,
    leave_dialog,
    read_json_file,
    safe_delete,
    write_json_file_atomic,
)
from Userbot.modules._infra.base import Module
from Userbot.modules.packages.join_left.const import (
    _AUTO_DELETE_DELAY,
    _AUTO_LEAVE_INTERVAL,
    _EDIT_THROTTLE,
    _FLOOD_PAD,
    _INVITE_CACHE_SHORT_TTL,
    _INVITE_CACHE_TTL,
    _LEFT_INTER_DELAY,
    _LEFT_MAX_FW_RETRIES,
    _LIST_CHUNK_SIZE,
    _MAX_FLOODWAIT_RETRIES,
    _MAX_JOIN_DELAY,
    _PENDING_MAX_SWEEPS,
    _REPORT_DELETE_DELAY,
    _SWEEP_ROUND_DELAY,
    _SWEEP_ROUNDS,
    _SWEEP_TIME_BUDGET,
    _TRACKING_VERSION,
)
from Userbot.modules.packages.join_left.entities import (
    _extract_invite_hash,
    extract_telegram_entities,
    is_command,
)
from Userbot.modules.packages.join_left.folders import (
    _add_single_peer_to_joined_folder,
    _create_joined_folder,
    _find_all_joined_folders,
    _folder_title,
    _get_folders,
    _peer_id,
    _remove_left_from_folders,
    ensure_exclude_archived,
)
from Userbot.modules.packages.join_left.joining import (
    JoinOutcome,
    invite_chat,
    is_already_member,
    join_channel_id,
    join_invite,
    join_numeric_id,
    join_username,
)
from Userbot.modules.packages.join_left.leave import (
    _leave_and_reset_joined_folder,
)
from Userbot.modules.packages.join_left.pacing import Pacer
from Userbot.modules.packages.join_left.post_join import (
    _archive_chat,
    _mute_chat,
)
from Userbot.modules.packages.join_left.types import (
    EnsureResult,
    PostJoinResult,
    _PendingActions,
)

# B-JL-01 (strengthened): errors that prove a link is invalid/expired.
# When ANY of these is encountered during a join batch, the ENTIRE batch must
# stop immediately — not just skip the current entity. This is the product
# decision: one invalid link means the user's intent for *this batch* cannot
# be safely inferred, so no further joins in the same command are attempted.
# If the user re-sends the command, the previously-failed link is re-attempted.
_INVALID_LINK_ERRORS: tuple[type, ...] = (
    errors.InviteHashInvalidError,
    errors.InviteHashExpiredError,
    errors.UsernameNotOccupiedError,
    errors.ChannelPrivateError,
)

_ICONS = {
    "username":             "📢",
    "channel_id":           "🔗",
    "numeric_id":           "🔢",
    "invite_with_username": "🛡",
    "invite_direct":        "🔑",
}
_BUSY = "⏳ یک عملیات دیگر `join`/`left`/`folder` در حال اجراست."
_SAVE_FAILED = "❌ خطا در ذخیره تنظیمات."


def _split_lines(lines: list[str], limit: int = _LIST_CHUNK_SIZE) -> list[str]:
    """Join *lines* into messages of at most *limit* characters."""
    chunks: list[str] = []
    current = ""
    for line in lines:
        line = line[:limit]
        if current and len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


@dataclass(slots=True)
class _Batch:
    """Counters and result lines of one `join` command."""
    results: list[str] = field(default_factory=list)
    post_results: list[tuple[object, PostJoinResult]] = field(default_factory=list)
    join_times: list[float] = field(default_factory=list)
    success: int = 0
    failed: int = 0
    requested: int = 0
    floods: int = 0


# ── Module ────────────────────────────────────────────────────────────────────

class JoinLeft(Module):
    """Join/leave chats with folder management, mute/archive, and auto-leave."""

    name = "join_left"
    category = "social"
    desc = "عضویت و ترک چت‌ها"
    _auto_delete_default_delay = _AUTO_DELETE_DELAY

    def __init__(self, context: ModuleContext) -> None:
        super().__init__(context)
        self._settings_file = self.cfg.settings_dir / "join_left.json"
        self._settings_lock = asyncio.Lock()
        # v3.2.15 (Phase 3): Lock for folder operations to prevent race between
        # auto-leave loop and manual folder reset command
        self._folder_lock = asyncio.Lock()
        # One join / left / folder command at a time.
        self._op_lock = asyncio.Lock()
        self._settings_unreadable = False
        self._migrated = False
        self._settings: dict = {
            "delay": 0.0,
            "join_mode": "safe",
            "auto_leave_days": None,
            # chat id -> ISO join time, or None for "never auto-leave"
            "joined_chats": {},
            "tracking_version": _TRACKING_VERSION,
        }
        self._auto_leave_task: asyncio.Task | None = None

        self._folder_cache: dict[int, tuple[float, list[DialogFilter]]] = {}

        # v3.2.0: joined chats whose mute / folder-add / archive has not fully
        # succeeded yet. Per-account, in memory (an instance attribute, not module
        # state, so hot-reload and multi-account isolation are unaffected).
        self._pending_actions: dict[int, _PendingActions] = {}

        # Layer 1: persistent invite hash → username cache
        self._invite_cache: dict[str, dict] = {}
        self._invite_cache_file = self.cfg.settings_dir / "join_left_invite_cache.json"
        self._invite_cache_lock = asyncio.Lock()

    def setup(self, client: TelegramClient) -> None:
        self._add_handler(client, events.NewMessage(outgoing=True), self._dispatch)
        self._load_settings_sync()
        self._load_invite_cache_sync()
        if self._migrated:
            self._migrated = False
            self._save_settings_sync()

        self._auto_leave_task = asyncio.create_task(
            self._auto_leave_loop(client),
            name=f"auto_leave_a{self.cfg.index}"
        )
        self._log_info("JoinLeft ready (mode=%s).", self._settings.get("join_mode", "safe"))

    def teardown(self, client: TelegramClient) -> None:
        if self._auto_leave_task and not self._auto_leave_task.done():
            self._auto_leave_task.cancel()
        self._auto_leave_task = None
        self._folder_cache.clear()
        self._pending_actions.clear()
        super().teardown(client)

    # ── Settings I/O ──────────────────────────────────────────────────────────

    def _load_settings_sync(self) -> None:
        data, err = read_json_file(self._settings_file)
        if err is not None:
            self._log_error("Settings load error (using defaults): %s", err)
            self._settings_unreadable = True
            return
        if data is None:
            return

        try:
            delay = float(data.get("delay", 0.0))
        except (TypeError, ValueError):
            delay = 0.0
        self._settings["delay"] = delay if 0 <= delay <= _MAX_JOIN_DELAY else 0.0

        days = data.get("auto_leave_days")
        self._settings["auto_leave_days"] = days if isinstance(days, int) and days > 0 else None

        mode = data.get("join_mode", "safe")
        self._settings["join_mode"] = mode if mode in ("fast", "safe", "human") else "safe"

        joined = data.get("joined_chats", {})
        if not isinstance(joined, dict):
            self._log_warning("joined_chats was %s (not a dict), resetting", type(joined).__name__)
            joined = {}
        if data.get("tracking_version") != _TRACKING_VERSION:
            # Older versions back-dated folder chats so they were left at once,
            # and those entries cannot be told apart: restart every countdown.
            now = self._now_iso()
            joined = {chat: (now if stamp else None) for chat, stamp in joined.items()}
            self._migrated = True
        self._settings["joined_chats"] = joined

    @staticmethod
    def _now_iso() -> str:
        return datetime.datetime.now(datetime.UTC).isoformat()

    def _save_settings_sync(self) -> bool:
        if self._settings_unreadable and self._settings_file.exists():
            backup = self._settings_file.with_name(
                f"{self._settings_file.name}.corrupt-{int(time.time())}"
            )
            try:
                shutil.copy2(self._settings_file, backup)
            except OSError as exc:
                self._log_error("Cannot back up %s, not overwriting it: %s",
                                self._settings_file.name, exc)
                return False
            self._log_warning("Unreadable settings backed up as %s", backup.name)
        self._settings_unreadable = False
        err = write_json_file_atomic(self._settings_file, self._settings, indent=4)
        if err is not None:
            self._log_error("Settings save error: %s", err)
            return False
        return True

    async def _save_settings(self) -> bool:
        return self._save_settings_sync()

    async def _update_setting(self, key: str, value) -> bool:
        """Change one setting; keep the old value if it cannot be saved."""
        async with self._settings_lock:
            old = self._settings[key]
            self._settings[key] = value
            if await self._save_settings():
                return True
            self._settings[key] = old
            return False

    # ── Invite Cache I/O (Layer 1) ────────────────────────────────────────────

    def _load_invite_cache_sync(self) -> None:
        data, err = read_json_file(self._invite_cache_file)
        if err is not None:
            self._log_debug("[Account%d] Invite cache load error (ignored): %s", self.cfg.index, err)
            self._invite_cache = {}
            return
        if isinstance(data, dict):
            self._invite_cache = data
            self._log_debug("[Account%d] Loaded %d invite cache entries.", self.cfg.index, len(self._invite_cache))

    async def _save_invite_cache(self) -> None:
        err = write_json_file_atomic(
            self._invite_cache_file, self._invite_cache, indent=2, tmp_suffix=".cache.tmp"
        )
        if err is not None:
            self._log_debug("[Account%d] Invite cache save error: %s", self.cfg.index, err)

    async def _prune_expired_invite_cache(self) -> None:
        now_ts = time.time()
        expired = [
            h for h, v in self._invite_cache.items()
            if (now_ts - v.get("ts", 0)) > _INVITE_CACHE_TTL
        ]
        # Also prune short-lived bad entries
        bad_expired = [
            h for h, v in self._invite_cache.items()
            if v.get("status") == "bad" and (now_ts - v.get("ts", 0)) > _INVITE_CACHE_SHORT_TTL
        ]
        all_expired = expired + bad_expired
        if all_expired:
            async with self._invite_cache_lock:
                for h in all_expired:
                    self._invite_cache.pop(h, None)
            self._log_debug("[Account%d] Pruned %d expired invite cache entries (%d valid, %d bad).", self.cfg.index, len(all_expired), len(expired), len(bad_expired))

    # ── Folder sync helper ────────────────────────────────────────────────────

    async def _sync_folder_to_tracking(self, client: TelegramClient) -> int:
        """I1: Sync peers from ALL joined* folders into auto-leave tracking."""
        days = self._settings.get("auto_leave_days")
        if days is None:
            return 0

        if not client.is_connected():
            return 0

        try:
            folders    = await _get_folders(client, self._folder_cache)
            all_joined = _find_all_joined_folders(folders)
            if not all_joined:
                return 0

            # Collect ALL non-self peers from ALL joined* folders
            all_peers = []
            for jf in all_joined:
                for p in (jf.include_peers or []):
                    if not isinstance(p, InputPeerSelf):
                        all_peers.append(p)

            if not all_peers:
                return 0

            now_iso = self._now_iso()

            added = 0
            async with self._settings_lock:
                for peer in all_peers:
                    pid = _peer_id(peer)
                    if pid is None:
                        continue
                    chat_id_str = str(pid)
                    if chat_id_str not in self._settings["joined_chats"]:
                        self._settings["joined_chats"][chat_id_str] = now_iso
                        added += 1

                if added > 0:
                    await self._save_settings()

            if added > 0:
                self._log_debug(
                    "[Account%d] Synced %d existing folder chats into tracking.",
                    self.cfg.index, added,
                )

            return added

        except Exception as exc:
            self._log_debug("[Account%d] Folder sync failed: %s", self.cfg.index, exc)
            return 0

    # ── Layer 1: Smart Invite Resolution ─────────────────────────────────────

    async def _resolve_invite_to_username(
        self,
        client: TelegramClient,
        invite_hash: str,
    ) -> str | None:
        """
        Layer 1: Try to resolve an invite hash to a public @username.

        Req 5 fix: CheckChatInviteRequest for an "already member" invite
        was previously NOT short-circuiting, causing the join path to then
        also call ImportChatInviteRequest — two API calls for the same
        entity, which caused disproportionate FloodWait. Now we catch
        UserAlreadyParticipantError here and cache it as private (None),
        preventing the double-request.

        I3: If _validate_invite_links pre-cached the result, this will hit
        the cache and skip the API call entirely.
        """
        cached = self._invite_cache.get(invite_hash)
        if cached is not None:
            cached_ts = cached.get("ts", 0)
            status = cached.get("status", "valid")
            # Use short TTL for known bad entries, regular TTL for valid entries
            ttl = _INVITE_CACHE_SHORT_TTL if status == "bad" else _INVITE_CACHE_TTL
            if (time.time() - cached_ts) < ttl:
                result = cached.get("username")
                self._log_debug(
                    "[Account%d] Invite cache HIT for hash %.8s...: username=%s (status=%s)",
                    self.cfg.index, invite_hash, result, status,
                )
                return result
            elif status == "bad":
                # Bad entry expired - remove it so it can be re-validated
                async with self._invite_cache_lock:
                    self._invite_cache.pop(invite_hash, None)

        self._log_debug(
            "[Account%d] Invite cache MISS for hash %.8s..., calling CheckChatInviteRequest",
            self.cfg.index, invite_hash,
        )

        try:
            result = await client(CheckChatInviteRequest(invite_hash))
        except errors.InviteHashInvalidError:
            async with self._invite_cache_lock:
                self._invite_cache[invite_hash] = {"username": None, "ts": time.time(), "status": "bad"}
            return None
        except errors.FloodError:
            raise
        except errors.UserAlreadyParticipantError:
            # Req 5 fix: cache as None (private/already-member), avoid double-request
            async with self._invite_cache_lock:
                self._invite_cache[invite_hash] = {"username": None, "ts": time.time(), "status": "valid"}
            # Signal caller that this is an "already member" case by re-raising
            raise
        except Exception as exc:
            self._log_debug(
                "[Account%d] CheckChatInviteRequest failed for %.8s...: %s",
                self.cfg.index, invite_hash, exc,
            )
            return None

        username: str | None = None

        for attr in ("chat", "channel"):
            obj = getattr(result, attr, None)
            if obj is not None and isinstance(obj, (Channel, Chat)):
                username = getattr(obj, "username", None) or None
                break

        if username == "":
            username = None

        self._log_debug(
            "[Account%d] Invite check result for %.8s...: username=%s (type=%s)",
            self.cfg.index, invite_hash, username, type(result).__name__,
        )

        async with self._invite_cache_lock:
            self._invite_cache[invite_hash] = {"username": username, "ts": time.time(), "status": "valid"}
        asyncio.create_task(self._save_invite_cache())

        return username

    # ── Per-join post-processing (mute, folder, archive) ──────────────────────

    async def _post_join_actions(
        self,
        client: TelegramClient,
        entity,
        account_index: int,
    ) -> PostJoinResult:
        """
        Req 3: Immediately after a successful join, in this exact order:
        1. Mute the chat        — keeps it archived (an unmuted archived chat is moved
                                  back to the main list by Telegram on its next message)
        2. Add to joined* folder (incremental, N1-safe copy-then-commit write)
        3. Archive the chat     — with exclude_archived on every other folder, this IS
                                  what hides the chat from them

        v3.2.0: the old step "add to exclude_peers of every OTHER folder" is gone —
        ensure_exclude_archived() does that job once per batch instead. The
        order (archive last) is kept as it was: it costs nothing. (Older comments
        claimed a folder update with exclude_archived=False "silently moves the
        chat back to folder_id=0"; that was never verified and is not relied on —
        see the v3.2.0 CHANGELOG correction.)

        Returns a PostJoinResult. Every failed step has already been logged at
        WARNING by its helper; _record_join() queues the chat for the retry sweep.
        """
        muted        = await _mute_chat(client, entity, account_index)
        async with self._folder_lock:
            folder_added = await _add_single_peer_to_joined_folder(
                client, entity, account_index, self._folder_cache
            )
        archived     = await _archive_chat(client, entity, account_index)
        return PostJoinResult(muted=muted, folder_added=folder_added, archived=archived)

    async def _record_join(
        self, client: TelegramClient, entity, *, already_member: bool = False,
    ) -> PostJoinResult:
        """
        The ONE place a joined chat is recorded (v3.2.0, Pattern 1.3 — three call sites
        used to repeat "write joined_chats, then run the post-join actions" and
        ignore the result): persist the tracking timestamp, run the post-join actions
        and, if any step failed, queue the chat in self._pending_actions for the
        retry sweep. Returns the PostJoinResult so the caller can report it.
        """
        async with self._settings_lock:
            tracked = self._settings["joined_chats"]
            if already_member:
                # Joined before this command: never auto-leave it because of it.
                tracked.setdefault(str(entity.id), None)
            else:
                tracked[str(entity.id)] = self._now_iso()
            await self._save_settings()

        result = await self._post_join_actions(client, entity, self.cfg.index)
        if result.complete:
            self._pending_actions.pop(entity.id, None)
        else:
            missing = result.missing()
            self._pending_actions[entity.id] = _PendingActions(entity=entity, missing=missing)
            self._log_warning(
                "Post-join actions incomplete for chat id=%s (missing: %s) — queued for retry.",
                entity.id, ", ".join(sorted(missing)),
            )
        return result

    async def _forget_joined_chat(self, chat_id: int) -> None:
        """Drop a chat we are no longer a member of from tracking AND from the retry queue."""
        async with self._settings_lock:
            self._settings["joined_chats"].pop(str(chat_id), None)
            await self._save_settings()
        self._pending_actions.pop(chat_id, None)

    async def _run_missing_steps(
        self, client: TelegramClient, chat_id: int, pending: _PendingActions
    ) -> bool:
        """Re-run the still-missing post-join steps of one chat. True once all are done."""
        entity = pending.entity
        if "mute" in pending.missing and await _mute_chat(client, entity, self.cfg.index):
            pending.missing.discard("mute")
        if "folder" in pending.missing:
            async with self._folder_lock:
                if await _add_single_peer_to_joined_folder(
                    client, entity, self.cfg.index, self._folder_cache
                ):
                    pending.missing.discard("folder")
        if "archive" in pending.missing and await _archive_chat(client, entity, self.cfg.index):
            pending.missing.discard("archive")

        if pending.missing:
            return False
        self._pending_actions.pop(chat_id, None)
        self._log_info("Retry completed the post-join actions of chat id=%s.", chat_id)
        return True

    async def _retry_missing_actions(self, client: TelegramClient, *, reason: str) -> tuple[int, int]:
        """
        Bounded retry sweep over chats whose mute / folder-add / archive failed.
        Runs at the end of every join batch and every 6 hours. Bounded three ways:
        _SWEEP_ROUNDS passes, a _SWEEP_TIME_BUDGET wall-clock ceiling, and
        _PENDING_MAX_SWEEPS sweeps per chat, after which the chat is given up on
        with a WARNING (it will not be retried again). Returns (resolved, still_pending).
        """
        if not self._pending_actions:
            return 0, 0

        for pending in self._pending_actions.values():
            pending.attempts += 1

        deadline = time.monotonic() + _SWEEP_TIME_BUDGET
        resolved = 0
        for round_no in range(_SWEEP_ROUNDS):
            if not self._pending_actions or time.monotonic() >= deadline:
                break
            if round_no > 0:
                await asyncio.sleep(_SWEEP_ROUND_DELAY)
            for chat_id, pending in list(self._pending_actions.items()):
                if time.monotonic() >= deadline:
                    self._log_warning(
                        "Retry sweep (%s) reached its %ds time budget — %d chat(s) left for later.",
                        reason, int(_SWEEP_TIME_BUDGET), len(self._pending_actions),
                    )
                    break
                if await self._run_missing_steps(client, chat_id, pending):
                    resolved += 1

        for chat_id, pending in list(self._pending_actions.items()):
            if pending.attempts >= _PENDING_MAX_SWEEPS:
                self._pending_actions.pop(chat_id, None)
                self._log_warning(
                    "Giving up on chat id=%s after %d sweeps — still missing: %s. "
                    "Fix it by hand (mute / archive / add to a joined* folder) or re-run `join`.",
                    chat_id, pending.attempts, ", ".join(sorted(pending.missing)),
                )

        remaining = len(self._pending_actions)
        if resolved or remaining:
            self._log_info(
                "Retry sweep (%s): resolved=%d still_pending=%d", reason, resolved, remaining
            )
        return resolved, remaining

    async def _reconcile_folders(self, client: TelegramClient, *, reason: str) -> EnsureResult:
        """
        Run ensure_exclude_archived() and absorb its outcome. Called at the end of every
        join batch, once at startup and every 6 hours — the last two cover folders the
        user creates (or edits to add type flags) after a batch. Never raises except
        CancelledError; a FloodError that escapes ensure_exclude_archived() (wait budget
        spent) is logged here at WARNING and the unfinished folders wait for the next run.
        """
        res = EnsureResult()
        try:
            async with self._folder_lock:
                await ensure_exclude_archived(
                    client, self.cfg.index, self._folder_cache, result=res, context=reason
                )
        except errors.FloodError as exc:
            self._log_warning(
                "Folder reconcile (%s) deferred by FloodWait %ds (%s): %s",
                reason, _flood_seconds(exc), type(exc).__name__, res.summary(),
            )
        except Exception as exc:
            res.fetch_error = res.fetch_error or f"{type(exc).__name__}: {exc}"
            self._log_error("Folder reconcile (%s) failed: %s: %s", reason, type(exc).__name__, exc)
        return res

    # ── I3: Pre-join invite link validation ───────────────────────────────────

    async def _validate_invite_links(
        self,
        client: TelegramClient,
        entities: list[tuple[str, str | int]],
    ) -> tuple[list, list]:
        """
        I3: Pre-join validation phase for invite_link entities only.

        Calls CheckChatInviteRequest for each invite_link before any joins start.
        Non-invite entities (username, channel_id, numeric_id) pass through
        unchanged to avoid extra API calls that could trigger FloodWait.

        Purpose: ONLY detect invalid/expired links so the entire operation can
        be cancelled early.  ChatInviteAlready and UserAlreadyParticipantError
        are NOT treated as "already joined" here — they go to `remaining` so
        the main loop's existing robust handlers deal with them.  This avoids
        false "already a member" reports caused by stale Telegram server state
        or a previous session's left-then-rejoin scenario.

        Returns:
        - invalid:   [(identifier, reason_str), ...] — expired/revoked links
        - remaining: [(entity_type, identifier), ...] — all other entities
        """
        invalid:   list[tuple] = []
        remaining: list[tuple] = []
        cache_updated = False

        for entity_type, identifier in entities:
            if entity_type != 'invite_link':
                remaining.append((entity_type, identifier))
                continue

            invite_hash = _extract_invite_hash(str(identifier))
            if not invite_hash:
                invalid.append((identifier, "لینک قابل parse نیست"))
                continue

            # Call CheckChatInviteRequest to validate
            #
            # v3.1.8 fix (G1): InviteHashExpiredError is a distinct Telethon
            # exception from InviteHashInvalidError — both are direct
            # subclasses of BadRequestError, siblings to each other, not
            # related by inheritance. Telegram raises InviteHashExpiredError
            # specifically when a link has run past its time/usage expiry
            # (the most common real-world "bad link" case), while
            # InviteHashInvalidError covers malformed/revoked hashes. Only
            # catching the latter meant expired links fell through to the
            # generic `except Exception` handler below, which explicitly
            # does NOT cancel the batch — the expired link was silently
            # treated as valid and the whole point of pre-validation (never
            # joining ANY chat if ANY link is bad) never triggered for this
            # exception type. Now both are caught identically.
            try:
                result = await client(CheckChatInviteRequest(invite_hash))
            except (errors.InviteHashInvalidError, errors.InviteHashExpiredError):
                invalid.append((identifier, "لینک منقضی یا نامعتبر است"))
                async with self._invite_cache_lock:
                    self._invite_cache[invite_hash] = {"username": None, "ts": time.time(), "status": "bad"}
                cache_updated = True
                continue
            except errors.UserAlreadyParticipantError:
                # We are (or recently were) a member.  Let the main loop handle
                # it — don't assume membership is still valid (the user may have
                # left since the last session and Telegram's server might still
                # transiently return this error).
                remaining.append((entity_type, identifier))
                continue
            except Exception as exc:
                # Unknown error — don't cancel; let the join phase handle it
                self._log_debug(
                    "[Account%d] Validation: unexpected error for %s: %s",
                    self.cfg.index, str(identifier)[:40], exc,
                )
                remaining.append((entity_type, identifier))
                continue

            if isinstance(result, ChatInviteAlready):
                # Telegram says we're a member — but this can be stale after
                # leaving and re-checking within the same Telegram server cache
                # window.  Route to remaining so the main loop verifies and
                # handles it (UserAlreadyParticipantError → post-join actions).
                # BUT also update the cache with the resolved username since the
                # invite IS valid and we just happen to already be a member.
                # This prevents stale cache entries that don't have the username.
                username: str | None = None
                for attr in ("chat", "channel"):
                    obj = getattr(result, attr, None)
                    if obj is not None and isinstance(obj, (Channel, Chat)):
                        username = getattr(obj, "username", None) or None
                        break
                async with self._invite_cache_lock:
                    self._invite_cache[invite_hash] = {"username": username, "ts": time.time(), "status": "valid"}
                cache_updated = True
                remaining.append((entity_type, identifier))
            else:
                # ChatInvite or ChatInvitePeek — valid, not yet joined.
                # Cache the username for Layer 1 smart resolution so that
                # _resolve_invite_to_username hits the cache instead of making
                # another CheckChatInviteRequest API call.
                username: str | None = None
                for attr in ("chat", "channel"):
                    obj = getattr(result, attr, None)
                    if obj is not None and isinstance(obj, (Channel, Chat)):
                        username = getattr(obj, "username", None) or None
                        break
                async with self._invite_cache_lock:
                    self._invite_cache[invite_hash] = {"username": username, "ts": time.time(), "status": "valid"}
                cache_updated = True
                remaining.append((entity_type, identifier))

        if cache_updated:
            asyncio.create_task(self._save_invite_cache())

        return invalid, remaining

    # ── I-JL-03: Pre-validate username and numeric_id entities ─────────────────

    async def _prevalidate_entities(
        self,
        client: TelegramClient,
        entities: list[tuple[str, str | int]],
    ) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        """
        I-JL-03: Pre-validate username and numeric_id entities.

        Ensures that invalid usernames or nonexistent numeric IDs are caught
        before the main join loop, so the "whole-batch-stop" rule (B-JL-01)
        applies consistently regardless of entity type — not just for invite links.

        Returns two lists of (identifier, reason) tuples:
        - invalid_usernames: usernames that resolve to errors
        - invalid_numeric_ids: numeric IDs that resolve to errors

        Only truly invalid (UsernameNotOccupiedError, ChannelPrivateError) are
        flagged here; transient errors are left to the main loop.
        """
        invalid_usernames: list[tuple[str, str]] = []
        invalid_numeric_ids: list[tuple[str, str]] = []

        for entity_type, identifier in entities:
            if entity_type == "username":
                try:
                    await client.get_input_entity(f"@{identifier}")
                except errors.UsernameNotOccupiedError:
                    invalid_usernames.append((str(identifier), "یوزرنیم وجود ندارد"))
                except errors.ChannelPrivateError:
                    invalid_usernames.append((str(identifier), "خصوصی/محدود"))
                except Exception:
                    # Transient or other error — let the main loop handle
                    pass
            elif entity_type == "numeric_id":
                try:
                    await client.get_entity(identifier)
                except errors.UsernameNotOccupiedError:
                    invalid_numeric_ids.append((str(identifier), "چت یافت نشد"))
                except errors.ChannelPrivateError:
                    invalid_numeric_ids.append((str(identifier), "خصوصی/محدود"))
                except Exception:
                    # Transient or other error — let the main loop handle
                    pass

        return invalid_usernames, invalid_numeric_ids

    # ── Dispatcher ────────────────────────────────────────────────────────────

    async def _dispatch(self, event) -> None:
        text  = (event.raw_text or "").strip()
        lower = text.lower()
        # Ordinary sentences starting with "join", "left", … are left alone.
        if not is_command(text):
            return
        parts = lower.split()
        cmd = parts[0]

        if cmd == "join":
            if len(parts) >= 3 and parts[1] == "delay":
                await self._handle_join_delay(event, parts[2])
            elif len(parts) >= 3 and parts[1] == "mode":
                await self._handle_join_mode(event, parts[2])
            elif event.is_reply:
                await self._exclusive(event, self._handle_join)
            else:
                await self._safe_edit_with_auto_delete(
                    event,
                    "⚠️ لطفاً به پیامی که لینک دارد reply کنید یا `join delay <seconds>` یا `join mode fast|safe|human` را بفرستید."
                )
        elif cmd == "left" and event.is_reply:
            await self._exclusive(event, self._handle_left)
        elif cmd == "folder":
            await self._handle_folder(event)
        elif cmd == "list":
            await self._handle_list(event)
        elif cmd == "autoleave":
            await self._handle_autoleave(event, parts)

    async def _exclusive(self, event, handler) -> None:
        if self._op_lock.locked():
            await self._safe_edit_with_auto_delete(event, _BUSY)
            return
        async with self._op_lock:
            await handler(event)

    # ── Helper: collect entities (I4 fix) ─────────────────────────────────────

    @staticmethod
    def _collect_entities(reply_msg, command_msg) -> list[tuple[str, str | int]]:
        """
        I4: Collect and deduplicate Telegram entities from reply + command messages
        and any inline keyboard buttons.

        Changed from set() (non-deterministic order) to dict.fromkeys()-style
        deduplication using an ordered dict. Links now appear in exactly the
        left-to-right order they were found in the message, preserving the
        user's intended join order.
        """
        seen: dict[tuple, None] = {}

        # Reply message has priority — its order is preserved first
        for ent in extract_telegram_entities(reply_msg.message):
            seen[ent] = None

        # Command message entities (e.g. links in the join command itself)
        for ent in extract_telegram_entities(command_msg.message):
            seen.setdefault(ent, None)  # don't overwrite if already present

        # Inline keyboard buttons on the reply message (both Telethon
        # generations: KeyboardButtonUrl on <= 1.44, KeyboardInlineButton +
        # InlineButtonTypeUrl on >= 1.45 — via get_inline_button_url()).
        if hasattr(reply_msg, "reply_markup") and isinstance(reply_msg.reply_markup, ReplyInlineMarkup):
            for row in reply_msg.reply_markup.rows:
                for button in row.buttons:
                    btn_url = get_inline_button_url(button)
                    if btn_url:
                        for ent in extract_telegram_entities(btn_url):
                            seen.setdefault(ent, None)

        return list(seen.keys())

    # ── Auto-Leave Logic ──────────────────────────────────────────────────────

    async def _handle_autoleave(self, event, parts: list[str]) -> None:
        client = event.client
        if not await self._is_saved_messages(event):
            return

        if len(parts) == 1:
            await self._safe_edit_with_auto_delete(
                event,
                "❌ فرمت: `autoleave <days>` یا `autoleave off` یا `autoleave status`"
            )
            return

        arg = parts[1]

        if arg == "status":
            days  = self._settings["auto_leave_days"]
            count = sum(1 for stamp in self._settings["joined_chats"].values() if stamp)
            state = f"✅ فعال ({days} روز)" if days else "❌ غیرفعال"
            await self._safe_edit_with_auto_delete(
                event,
                f"📊 **وضعیت Auto-Leave:**\n"
                f"• وضعیت: {state}\n"
                f"• چت‌های ردیابی‌شده: `{count}` چت"
            )
            return

        if arg == "off":
            if not await self._update_setting("auto_leave_days", None):
                await self._safe_edit_with_auto_delete(event, _SAVE_FAILED)
                return
            await self._safe_edit_with_auto_delete(event, "✅ Auto-Leave غیرفعال شد.")
            self._log_debug("[Account%d] Auto-leave disabled", self.cfg.index)
            return

        try:
            days = int(arg)
            if days <= 0:
                raise ValueError
        except ValueError:
            await self._safe_edit_with_auto_delete(event, "❌ تعداد روز باید یک عدد مثبت باشد.")
            return

        if not await self._update_setting("auto_leave_days", days):
            await self._safe_edit_with_auto_delete(event, _SAVE_FAILED)
            return
        await self._safe_edit_with_auto_delete(event, f"✅ Auto-Leave روی `{days}` روز تنظیم شد.")
        self._log_debug("[Account%d] Auto-leave set to %d days", self.cfg.index, days)

        synced = await self._sync_folder_to_tracking(client)
        if synced > 0:
            self._log_debug(
                "[Account%d] Synced %d existing folder chats into auto-leave tracking.",
                self.cfg.index, synced,
            )

    async def _auto_leave_loop(self, client: TelegramClient) -> None:
        for _ in range(60):
            if client.is_connected():
                break
            try:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                return

        try:
            if self._settings.get("auto_leave_days") is not None:
                await self._sync_folder_to_tracking(client)

            # Prune expired invite cache entries periodically (every auto-leave cycle)
            asyncio.create_task(self._prune_expired_invite_cache())

            reason = "startup"
            while True:
                if client.is_connected():
                    # One failed cycle must not end the loop for good.
                    try:
                        await self._retry_missing_actions(client, reason=reason)
                        await self._reconcile_folders(client, reason=reason)
                        async with self._folder_lock:
                            await self._check_auto_leave(client)
                    except Exception as exc:
                        self._log_error("Auto-leave cycle failed: %s: %s", type(exc).__name__, exc)
                reason = "periodic"
                await asyncio.sleep(_AUTO_LEAVE_INTERVAL)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self._log_error("Auto-leave loop crashed: %s", exc)

    async def _check_auto_leave(self, client: TelegramClient) -> None:
        """
        Leave tracked chats that have been joined for at least `auto_leave_days` days.

        AGE-BASED ONLY: only chats whose stored join time has aged out are examined.
        (Older docstrings claimed this also "verifies manual leaves" for every
        tracked chat; it never did. A chat the account left by hand is cleaned up
        lazily — when it ages out, the leave attempt finds we are no longer a
        participant and the branches below clean tracking AND folders.)

        Req 5: paced loop with FloodWait retry cap.
        v3.2.0 (Pattern 1.3): EVERY branch that establishes "we are no longer a member"
        — successful leave, not-a-participant, private/inaccessible, not found —
        now removes the chat from tracking AND from all joined* folders through the
        shared _remove_left_from_folders(). Previously only the success branch
        touched the folders, so the other three left stale entries that used up
        the 100-chat cap and showed up in `list`.
        """
        if not client.is_connected():
            return

        days = self._settings.get("auto_leave_days")
        if days is None:
            return

        if not isinstance(self._settings.get("joined_chats"), dict):
            self._log_warning("joined_chats is not a dict, resetting")
            self._settings["joined_chats"] = {}
            await self._save_settings()
            return

        now      = datetime.datetime.now(datetime.UTC)
        to_leave: list[tuple[int, str]] = []

        async with self._settings_lock:
            for chat_id_str, joined_at_str in list(self._settings["joined_chats"].items()):
                try:
                    joined_at = datetime.datetime.fromisoformat(joined_at_str)
                    if joined_at.tzinfo is None:
                        joined_at = joined_at.replace(tzinfo=datetime.UTC)
                    if (now - joined_at).days >= days:
                        to_leave.append((int(chat_id_str), joined_at_str))
                except Exception:
                    continue

        for idx, (chat_id, joined_at_str) in enumerate(to_leave):
            gone = None   # entity (or raw id) of a chat this account is no longer a member of
            try:
                entity = await client.get_entity(chat_id)
                name   = getattr(entity, "title", None) or getattr(entity, "first_name", None) or str(chat_id)

                if isinstance(entity, User):
                    # "Leaving" a private chat would delete its history.
                    async with self._settings_lock:
                        self._settings["joined_chats"][str(chat_id)] = None
                        await self._save_settings()
                    continue
                await leave_dialog(client, entity)

                gone = entity
                self._log_debug("Auto-left '%s' (id=%d, joined %s).", name, chat_id, joined_at_str)
                await self._forget_joined_chat(chat_id)

            except errors.UserNotParticipantError:
                self._log_debug("Auto-leave: not participant in %d, removing from tracking", chat_id)
                await self._forget_joined_chat(chat_id)
                try:
                    gone = await client.get_entity(chat_id)
                except Exception:
                    gone = chat_id

            except errors.ChannelPrivateError:
                self._log_debug("Auto-leave: channel %d is private/inaccessible, removing from tracking", chat_id)
                await self._forget_joined_chat(chat_id)
                gone = chat_id

            except (ValueError, errors.UsernameNotOccupiedError) as exc:
                self._log_debug("Auto-leave: entity %d not found (%s), removing from tracking", chat_id, exc)
                await self._forget_joined_chat(chat_id)
                gone = chat_id

            except errors.FloodError as exc:
                self._log_warning(
                    "Auto-leave FloodWait %ds (%s) for %d (will retry next cycle).",
                    _flood_seconds(exc), type(exc).__name__, chat_id,
                )
                await asyncio.sleep(min(_flood_seconds(exc) + _FLOOD_PAD, 60))

            except Exception as exc:
                self._log_warning("Auto-leave failed for %d (will retry): %s: %s", chat_id, type(exc).__name__, exc)

            # I1 + v3.2.0: remove from ALL joined* folders + scoped legacy sweep
            if gone is not None:
                await _remove_left_from_folders(client, [gone], self.cfg.index, self._folder_cache)

            # Req 5: pace the auto-leave loop
            if idx < len(to_leave) - 1:
                await asyncio.sleep(_LEFT_INTER_DELAY)

    # ── JOIN DELAY ────────────────────────────────────────────────────────────

    async def _handle_join_delay(self, event, arg: str) -> None:
        try:
            delay = float(arg)
            if not (math.isfinite(delay) and 0 <= delay <= _MAX_JOIN_DELAY):
                raise ValueError
        except ValueError:
            await self._safe_edit_with_auto_delete(
                event,
                "❌ تاخیر باید یک عدد مثبت باشد (مثلاً `join delay 5`)."
            )
            return

        if not await self._update_setting("delay", delay):
            await self._safe_edit_with_auto_delete(event, _SAVE_FAILED)
            return

        mode_note = ""
        if delay == 0.0:
            mode_note = f"\n💡 Smart throttling فعال شد (mode: `{self._settings.get('join_mode', 'safe')}`)."
        else:
            mode_note = "\n💡 Smart throttling غیرفعال شد (delay ثابت اعمال می‌شود)."

        await self._safe_edit_with_auto_delete(
            event,
            f"✅ تاخیر بین جوین‌ها روی `{delay}` ثانیه تنظیم شد.{mode_note}"
        )
        self._log_debug("[Account%d] Join delay set to %.2f seconds", self.cfg.index, delay)

    # ── JOIN MODE ─────────────────────────────────────────────────────────────

    async def _handle_join_mode(self, event, mode_arg: str) -> None:
        if mode_arg not in ("fast", "safe", "human"):
            await self._safe_edit_with_auto_delete(
                event,
                "❌ مقادیر معتبر: `fast` | `safe` | `human`\n"
                "• `fast`  — بدون throttling (سریع‌ترین)\n"
                "• `safe`  — حل هوشمند لینک + تأخیر بر اساس ریسک [پیش‌فرض]\n"
                "• `human` — تمام لایه‌های ضد-FloodWait (کندترین ولی ایمن‌ترین)"
            )
            return

        if not await self._update_setting("join_mode", mode_arg):
            await self._safe_edit_with_auto_delete(event, _SAVE_FAILED)
            return

        desc = {
            "fast":  "بدون smart throttling و batching — سریع‌ترین",
            "safe":  "حل هوشمند لینک + تأخیر بر اساس ریسک — پیش‌فرض",
            "human": "تمام ۴ لایه ضد-FloodWait با jitter — ایمن‌ترین",
        }[mode_arg]
        await self._safe_edit_with_auto_delete(
            event,
            f"✅ حالت جوین تنظیم شد: `{mode_arg}`\n📋 {desc}"
        )
        self._log_debug("[Account%d] Join mode set to: %s", self.cfg.index, mode_arg)

    # ── FOLDER & LIST ─────────────────────────────────────────────────────────

    async def _handle_folder(self, event) -> None:
        """
        I1: Create or reset ALL joined* folders.
        - If none exist: creates base 'joined' folder.
        - If any exist: leaves all chats from all joined* folders, deletes
          joined2/joined3/…, and recreates only the base 'joined' folder.
        v3.2.15 (Phase 3): Uses folder lock to prevent race with auto-leave loop.
        """
        client = event.client
        if not await self._is_saved_messages(event):
            return

        if self._op_lock.locked():
            await self._safe_edit_with_auto_delete(event, _BUSY)
            return
        try:
            async with self._op_lock, self._folder_lock:
                await self._reset_folders(event, client)
        except Exception as exc:
            self._log_error("Folder command failed: %s: %s", type(exc).__name__, exc)
            await self._safe_edit(event, f"❌ عملیات فولدر ناموفق بود: `{type(exc).__name__}`")

    async def _reset_folders(self, event, client: TelegramClient) -> None:
        await self._safe_edit(event, "🔄 در حال بررسی فولدرهای joined...")
        folders    = await _get_folders(client, self._folder_cache)
        all_joined = _find_all_joined_folders(folders)

        if not all_joined:
            if await _create_joined_folder(
                client, self.cfg.index, self._folder_cache, number=1
            ) is None:
                await self._safe_edit(event, "❌ ساخت فولدر **'joined'** ناموفق بود.")
                return
            await self._safe_edit_with_auto_delete(
                event,
                "✅ فولدر **'joined'** ساخته شد.\n📌 Saved Messages پین شد."
            )
            self._log_debug("[Account%d] Created 'joined' folder", self.cfg.index)
        else:
            folder_names = "، ".join(f"'{_folder_title(f)}'" for f in all_joined)
            await self._safe_edit(
                event,
                f"🔄 در حال ترک تمام چت‌های {folder_names} و ریست...",
            )
            left, failed, left_ids = await _leave_and_reset_joined_folder(
                client, self.cfg.index, self._folder_cache
            )
            # Forget only the chats that were really left.
            async with self._settings_lock:
                for chat_id in left_ids:
                    self._settings["joined_chats"].pop(str(chat_id), None)
                    self._pending_actions.pop(chat_id, None)
                await self._save_settings()

            extra_folders_note = ""
            if len(all_joined) > 1 and not failed:
                extra_folders_note = (
                    f"\n🗑 `{len(all_joined) - 1}` فولدر اضافی "
                    f"({', '.join(_folder_title(f) for f in all_joined[1:])}) حذف شد."
                )

            msg = f"✅ فولدرهای joined ریست شد.\n• ترک شده: {left} چت\n"
            if failed:
                msg += f"• ناموفق: {failed} چت (فولدرشان نگه داشته شد)\n"
            msg += extra_folders_note
            msg += "\n📌 Saved Messages پین شد."
            await self._safe_edit_with_auto_delete(event, msg)
            self._log_debug(
                "[Account%d] Reset all joined* folders (count=%d, left=%d, failed=%d)",
                self.cfg.index, len(all_joined), left, failed,
            )

    async def _handle_list(self, event) -> None:
        """
        I1 + I6: Show all chats from ALL joined* folders, paginated at
        ~3500 chars. Each peer shows which folder it belongs to when there
        are multiple joined* folders.
        """
        client = event.client
        if not await self._is_saved_messages(event):
            return

        await self._safe_edit(event, "🔍 در حال بارگذاری محتوای فولدرهای joined...")
        try:
            folders = await _get_folders(client, self._folder_cache)
        except Exception as exc:
            self._log_warning("list: cannot read folders: %s", exc)
            await self._safe_edit(event, f"❌ خواندن فولدرها ناموفق بود: `{type(exc).__name__}`")
            return
        all_joined = _find_all_joined_folders(folders)

        if not all_joined:
            await self._safe_edit_with_auto_delete(event, "ℹ️ هیچ فولدر **joined** وجود ندارد.")
            return

        # Collect all non-self peers from all joined* folders
        all_peers: list[tuple] = []  # (peer, folder_title_str)
        for jf in all_joined:
            ftitle = _folder_title(jf)
            for p in (jf.include_peers or []):
                if not isinstance(p, InputPeerSelf):
                    all_peers.append((p, ftitle))

        if not all_peers:
            folder_names = "، ".join(f"**'{_folder_title(f)}'**" for f in all_joined)
            await self._safe_edit_with_auto_delete(
                event,
                f"ℹ️ فولدرهای {folder_names} خالی هستند (فقط Saved Messages)."
            )
            return

        total         = len(all_peers)
        multi_folder  = len(all_joined) > 1
        folder_header = (
            f"📁 **فولدرهای joined ({len(all_joined)} فولدر) — {total} چت در مجموع:**\n"
            if multi_folder else
            f"📁 **فولدر '{_folder_title(all_joined[0])}' — {total} چت:**\n"
        )

        lines: list[str] = [folder_header]
        for i, (peer, ftitle) in enumerate(all_peers, 1):
            pid = _peer_id(peer)
            try:
                entity = await client.get_entity(peer)
                name   = getattr(entity, "title", None) or getattr(entity, "first_name", None) or str(pid)
                uname  = getattr(entity, "username", None)
                tag    = f"@{uname}" if uname else f"`{pid}`"
                if multi_folder:
                    lines.append(f"{i}. [{ftitle}] **{name}** — {tag}")
                else:
                    lines.append(f"{i}. **{name}** — {tag}")
            except Exception:
                if multi_folder:
                    lines.append(f"{i}. [{ftitle}] `{pid}`")
                else:
                    lines.append(f"{i}. `{pid}`")

        await self._send_report(event, event, lines)

        self._log_debug(
            "[Account%d] Listed %d chats from %d joined* folder(s)",
            self.cfg.index, total, len(all_joined),
        )

    # ── Reports ───────────────────────────────────────────────────────────────

    async def _send_report(self, event, message, lines: list[str]) -> None:
        """
        Put *lines* into *message*, overflow into new messages, and remove
        them all after _REPORT_DELETE_DELAY.
        """
        first, *rest = _split_lines(lines)
        sent = []
        if await self._safe_edit(message, first, parse_mode="Markdown"):
            sent.append(message)
        else:
            rest.insert(0, first)
        for chunk in rest:
            try:
                sent.append(await event.respond(chunk, parse_mode="Markdown"))
            except Exception as exc:
                self._log_warning("Could not send a report part: %s", exc)
        for item in sent:
            self._track_delete_task(item, _REPORT_DELETE_DELAY)

    @staticmethod
    async def _show(message, text: str) -> None:
        """Best-effort progress update."""
        try:
            await message.edit(text, parse_mode="Markdown")
        except Exception:
            pass

    # ── JOIN ──────────────────────────────────────────────────────────────────

    async def _handle_join(self, event) -> None:
        """
        `join`: validate every link first, join one by one (paced, with a
        bounded FloodWait retry), then finish the post-join actions and report.
        One invalid or expired link stops the whole batch.
        """
        client = event.client
        reply_msg = await event.get_reply_message()
        if not reply_msg:
            return

        entities = self._collect_entities(reply_msg, event.message)
        if not entities:
            await self._safe_edit_with_auto_delete(event, "ℹ️ هیچ لینک، یوزرنیم یا ID تلگرامی یافت نشد.")
            return

        mode = self._settings.get("join_mode", "safe")
        user_delay = self._settings.get("delay", 0.0)
        pacer = Pacer(mode, user_delay)
        total = len(entities)

        try:
            progress = await event.edit(
                f"🔍 `{total}` مورد یافت شد. (mode: `{mode}`, delay: `{user_delay}s`)\n"
                f"⏳ در حال جوین..."
            )
        except Exception as exc:
            self._log_error("Failed to create join progress message: %s", exc)
            return

        if pacer.smart and len(self._invite_cache) > 200:
            asyncio.create_task(self._prune_expired_invite_cache())

        entities, invalid = await self._prevalidate(client, progress, entities)
        if invalid:
            lines = "\n".join(f"• `{str(ident)[:60]}` — {reason}" for ident, reason in invalid)
            await self._send_report(event, progress, (
                f"⛔ **عملیات لغو شد — لینک‌های نامعتبر یافت شد:**\n\n{lines}\n\n"
                "ℹ️ لطفاً لینک‌های نامعتبر را حذف یا اصلاح کنید و دوباره تلاش کنید."
            ).split("\n"))
            return

        batch = _Batch()
        mode_label = {"fast": "⚡ fast", "safe": "🛡 safe", "human": "🧘 human"}.get(mode, mode)
        start = time.monotonic()
        last_edit = 0.0

        for idx, (kind, identifier) in enumerate(entities, 1):
            join_type, stop = await self._join_one(client, progress, batch, pacer, kind, identifier)
            if stop:
                break

            if time.monotonic() - last_edit > _EDIT_THROTTLE:
                text = (f"🔄 در حال جوین... ({idx}/{len(entities)}) {mode_label}\n"
                        f"آخرین: {batch.results[-1] if batch.results else '-'}")
                if pacer.multiplier > 1.0:
                    text += f"\n_mult: {pacer.multiplier:.1f}×_"
                await self._show(progress, text)
                last_edit = time.monotonic()

            if idx == len(entities):
                break
            delay = pacer.delay(join_type)
            if delay > 0:
                await asyncio.sleep(delay)
            cooldown = pacer.cooldown()
            if cooldown:
                seconds, message = cooldown
                await self._show(progress, (
                    f"🧘 {message} — {seconds:.0f}s\n"
                    f"_تا کنون: {batch.success} موفق / {batch.failed} ناموفق_"
                ))
                await asyncio.sleep(seconds)

        await self._finish_join(event, client, progress, batch, pacer, time.monotonic() - start)

    async def _prevalidate(self, client: TelegramClient, progress, entities: list):
        """Return (entities to join, [(identifier, reason)] of invalid ones)."""
        await self._show(progress, f"🔍 `{len(entities)}` مورد یافت شد.\n⏳ در حال بررسی اعتبار...")
        invalid, remaining = await self._validate_invite_links(client, entities)
        bad_usernames, bad_ids = await self._prevalidate_entities(client, remaining)
        return remaining, invalid + bad_usernames + bad_ids

    async def _attempt_join(
        self, client: TelegramClient, pacer: Pacer, kind: str, identifier,
    ) -> JoinOutcome:
        if kind == "username":
            return await join_username(client, identifier)
        if kind == "channel_id":
            return await join_channel_id(client, identifier)
        if kind == "numeric_id":
            return await join_numeric_id(client, identifier)

        invite_hash = _extract_invite_hash(str(identifier))
        if not invite_hash:
            return JoinOutcome("unparsable", str(identifier), kind)
        username = None
        if pacer.smart:
            try:
                username = await self._resolve_invite_to_username(client, invite_hash)
            except errors.UserAlreadyParticipantError:
                chat = await invite_chat(client, invite_hash)
                return JoinOutcome("already", str(identifier), kind, chat)

        outcome = await join_invite(client, str(identifier), invite_hash, username)
        if (pacer.smart and not username and outcome.status == "joined"
                and outcome.entity is not None):
            async with self._invite_cache_lock:
                self._invite_cache[invite_hash] = {
                    "username": getattr(outcome.entity, "username", None),
                    "ts": time.time(), "status": "valid",
                }
            asyncio.create_task(self._save_invite_cache())
        return outcome

    async def _join_one(
        self, client: TelegramClient, progress, batch: _Batch, pacer: Pacer,
        kind: str, identifier,
    ) -> tuple[str, bool]:
        """
        Join one entity, waiting out FloodWaits, and record the result.
        Returns (join type for pacing, True to stop the whole batch).
        """
        started = time.monotonic()
        for attempt in range(_MAX_FLOODWAIT_RETRIES + 1):
            try:
                outcome = await self._attempt_join(client, pacer, kind, identifier)
                await self._record_outcome(client, batch, pacer, identifier, outcome, started)
                return outcome.join_type, False
            except errors.FloodError as exc:
                batch.floods += 1
                if attempt == _MAX_FLOODWAIT_RETRIES:
                    self._log_warning("FloodWait retry cap exceeded for '%s' — skipping.", identifier)
                    batch.results.append(f"⏳ [{identifier}] — FloodWait زیاد، رد شد")
                    batch.failed += 1
                    return kind, False
                seconds = _flood_seconds(exc)
                wait, severity = pacer.flood(seconds)
                label = f"{identifier} [{severity}: {seconds}s]" if severity else str(identifier)
                await self._flood_countdown(progress, batch, wait, label)
            except errors.InviteRequestSentError:
                batch.requested += 1
                batch.results.append(f"[{identifier}] — ⏳ درخواست ارسال شد")
                return kind, False
            except Exception as exc:
                self._log_debug("Join '%s' raised %s: %s", str(identifier)[:40],
                                type(exc).__name__, exc)
                if is_already_member(exc):
                    batch.success += 1
                    batch.results.append(f"ℹ️ [{identifier}] — قبلاً عضو بود (جوین موفق)")
                    return kind, False
                batch.failed += 1
                if isinstance(exc, (errors.InviteHashInvalidError, errors.InviteHashExpiredError)):
                    status = "❌ لینک منقضی یا نامعتبر"
                elif isinstance(exc, errors.UsernameNotOccupiedError):
                    status = "❌ یوزرنیم وجود ندارد"
                elif isinstance(exc, errors.ChannelPrivateError):
                    status = "🔒 خصوصی/محدود"
                else:
                    status = f"❌ خطا: {str(exc)[:40]}"
                batch.results.append(f"[{identifier}] — {status}")
                return kind, isinstance(exc, _INVALID_LINK_ERRORS)
        return kind, False

    async def _record_outcome(
        self, client: TelegramClient, batch: _Batch, pacer: Pacer,
        identifier, outcome: JoinOutcome, started: float,
    ) -> None:
        if outcome.status in ("webview", "user", "unparsable"):
            reason = {
                "webview": "⚠️ [{}] — نیاز به WebView/Bot دارد، رد شد",
                "user": "⚠️ [{}] — کاربر است، نه گروه یا کانال",
                "unparsable": "❌ [{}] — لینک قابل parse نیست",
            }[outcome.status]
            batch.results.append(reason.format(outcome.label))
            batch.failed += 1
            return

        already = outcome.status == "already"
        entity = outcome.entity
        title = getattr(entity, "title", None) or str(identifier)
        batch.results.append(
            f"ℹ️ [{title}] — قبلاً عضو بود (جوین موفق)" if already
            else f"{_ICONS.get(outcome.join_type, '✅')} [{title}] ✅"
        )
        batch.success += 1
        batch.join_times.append(time.monotonic() - started)
        pacer.success()
        if entity is not None:
            result = await self._record_join(client, entity, already_member=already)
            batch.post_results.append((entity, result))

    async def _flood_countdown(self, progress, batch: _Batch, seconds: int, label: str) -> None:
        step = 5 if seconds < 60 else 30
        remaining = seconds
        while remaining > 0:
            await self._show(progress, (
                f"⏳ **FloodWait** — `{label}`\n"
                f"⏱ باقی‌مانده: **{remaining}s**\n"
                f"_تا کنون: {batch.success} موفق / {batch.failed} ناموفق_"
            ))
            await asyncio.sleep(min(remaining, step))
            remaining -= step

    async def _finish_join(
        self, event, client: TelegramClient, progress, batch: _Batch, pacer: Pacer, total: float,
    ) -> None:
        """Retry incomplete post-join actions, protect the folders, report."""
        await self._show(progress, (
            f"🧹 در حال نهایی‌سازی (mute / فولدر / archive)...\n"
            f"_تا کنون: {batch.success} موفق / {batch.failed} ناموفق_"
        ))
        if batch.post_results:
            await self._retry_missing_actions(client, reason="join batch")
        ensure_res = await self._reconcile_folders(client, reason="join batch")

        times = batch.join_times
        lines = [f"--- **نتایج جوین** ({pacer.mode}) ---", *batch.results, "------------------",
                 "📊 **آمار تفصیلی:**",
                 f"• ✅ موفق: `{batch.success}` | ❌ ناموفق: `{batch.failed}` | "
                 f"⏳ FloodWait: `{batch.floods}`"]
        if batch.requested:
            lines.append(f"• 📨 درخواست عضویت ارسال‌شده: `{batch.requested}`")
        lines += [
            f"• ⏱ زمان کل: `{total:.1f}s` | میانگین: `{sum(times) / len(times) if times else 0:.2f}s`",
            f"• 🚀 سریع‌ترین: `{min(times, default=0):.2f}s` | 🐢 کندترین: `{max(times, default=0):.2f}s`",
        ]
        by_username = sum(1 for r in batch.results if "🛡" in r)
        if pacer.smart and by_username:
            lines.append(f"🛡 `{by_username}` لینک از invite به username تبدیل شد (Layer 1)")

        if batch.post_results:
            unresolved = [e for e, _ in batch.post_results
                          if getattr(e, "id", None) in self._pending_actions]
            done = len(batch.post_results) - len(unresolved)
            lines.append(f"📁 `{done}`/`{len(batch.post_results)}` چت کامل پردازش شد "
                         "(mute + فولدر + archive).")
            if unresolved:
                names = {"mute": "mute", "folder": "فولدر", "archive": "archive"}
                missing = sorted({names[m] for e in unresolved
                                  for m in self._pending_actions[e.id].missing})
                lines.append(f"⚠️ `{len(unresolved)}` چت ناقص ماند ({'، '.join(missing)}) — "
                             "بعداً خودکار دوباره تلاش می‌شود (جزئیات در لاگ).")
        if ensure_res.changed:
            note = f"🗂 فولدرها: `{ensure_res.updated}` به‌روزرسانی شد (exclude_archived)"
            if ensure_res.problems:
                note += f" | ⚠️ `{ensure_res.problems}` ناموفق/معوق (جزئیات در لاگ)"
            lines.append(note + ".")

        await self._send_report(event, progress, lines)
        self._log_debug(
            "Join completed: mode=%s, success=%d, fail=%d, flood=%d, time=%.1fs",
            pacer.mode, batch.success, batch.failed, batch.floods, total,
        )

    # ── LEFT ──────────────────────────────────────────────────────────────────

    async def _handle_left(self, event) -> None:
        """
        I1: After leaving, remove from ALL joined* folders.
        I5: Fixed invite-link membership detection (isinstance check).
        N3: Deduplicate input entities to prevent double-leave.
        v3.2.0: no exclusion lists to clean any more (exclude_archived keeps archived
        chats hidden); the shared _remove_left_from_folders() also sweeps legacy
        exclude_peers entries of the chats left, and now runs for the
        "not a participant" case too (Pattern 1.3).
        Req 5: Paced loop with FloodWait retry cap.
        """
        client    = event.client
        reply_msg = await event.get_reply_message()
        if not reply_msg:
            return

        # I4: use the updated ordered-list _collect_entities
        raw_entities = self._collect_entities(reply_msg, event.message)
        if not raw_entities:
            await self._safe_edit_with_auto_delete(event, "ℹ️ هیچ لینک، یوزرنیم یا ID تلگرامی یافت نشد.")
            return

        # N3: Deduplicate to prevent double-leave when same link appears twice
        all_entities = list(dict.fromkeys(raw_entities))

        try:
            processing_msg = await event.edit(f"🔍 `{len(all_entities)}` مورد یافت شد. در حال ترک...")
        except Exception as exc:
            self._log_error("Failed to create leave progress message: %s", exc)
            return

        results: list[str] = []
        left_entities: list = []
        any_successful_left = False

        for idx, (entity_type, identifier) in enumerate(all_entities):
            fw_retries = 0

            while True:
                try:
                    target_entity = None

                    if entity_type == 'channel_id':
                        chan_id = int(f"-100{identifier}")
                        try:
                            target_entity = await client.get_entity(chan_id)
                        except Exception:
                            target_entity = await client.get_entity(identifier)
                    elif entity_type == 'username':
                        target_entity = await client.get_entity(f"@{identifier}")
                    elif entity_type == 'numeric_id':
                        target_entity = await client.get_entity(identifier)
                    elif entity_type == 'invite_link':
                        invite_hash = _extract_invite_hash(str(identifier))
                        if not invite_hash:
                            results.append(f"❌ [{identifier}] — لینک قابل parse نیست")
                            break
                        # I5: Use isinstance(ChatInviteAlready) instead of fragile attr loop.
                        # ChatInviteAlready (already a member) has .chat.
                        # ChatInvite (not a member) does NOT have .chat — we can't leave
                        # a chat we haven't joined.
                        try:
                            result_check = await client(CheckChatInviteRequest(invite_hash))
                            if isinstance(result_check, ChatInviteAlready):
                                target_entity = result_check.chat
                            # else: ChatInvite → not a member → target_entity stays None
                        except errors.UserAlreadyParticipantError:
                            # Some Telegram API layers raise this instead of returning
                            # ChatInviteAlready. We know we're a member but can't
                            # retrieve the entity from the hash alone in this path.
                            results.append(
                                f"⚠️ [{str(identifier)[:40]}] — "
                                f"عضو هستید اما شناسه از طریق لینک قابل دریافت نیست"
                            )
                            break
                        except Exception as exc:
                            results.append(f"❌ [{identifier}] — خطا ({str(exc)[:40]})")
                            break

                    if target_entity is None:
                        # v3.1.10: the ONLY way to reach this check is an invite link that
                        # resolved (CheckChatInviteRequest answered) but where this account is
                        # NOT a member — there is nothing to leave. It used to report "not
                        # found" (❌), which is wrong: the link was found. Same wording as the
                        # UserNotParticipantError handler below, which is the same situation.
                        results.append(f"ℹ️ [{identifier}] — از قبل عضو نبود")
                        break

                    if isinstance(target_entity, User):
                        # "Leaving" a private chat would delete its history.
                        results.append(f"⚠️ [{identifier}] — گفت‌وگوی خصوصی است، حذف نشد")
                        break

                    name = (
                        getattr(target_entity, "title", None)
                        or getattr(target_entity, "first_name", None)
                        or str(identifier)
                    )

                    await leave_dialog(client, target_entity)

                    results.append(f"✅ [{name}] — ترک شد")
                    any_successful_left = True
                    left_entities.append(target_entity)
                    await self._forget_joined_chat(target_entity.id)

                    break

                except errors.UserNotParticipantError:
                    results.append(f"ℹ️ [{identifier}] — از قبل عضو نبود")
                    # v3.2.0 (Pattern 1.3): we are not a member, so a stale joined* entry /
                    # tracking record / legacy exclusion for this chat must go too.
                    if target_entity is not None:
                        left_entities.append(target_entity)
                        await self._forget_joined_chat(target_entity.id)
                    break

                except errors.FloodError as exc:
                    fw_retries += 1
                    if fw_retries > _LEFT_MAX_FW_RETRIES:
                        self._log_warning(
                            "[Account%d] Left: FloodWait retry cap on '%s' — skipping.",
                            self.cfg.index, identifier,
                        )
                        results.append(f"⏳ [{identifier}] — FloodWait زیاد، رد شد")
                        break
                    self._log_debug("Left FloodWait %ds (%s)", _flood_seconds(exc), type(exc).__name__)
                    try:
                        await processing_msg.edit(f"⏳ Flood wait {_flood_seconds(exc)}s برای `{identifier}`...")
                    except Exception:
                        pass
                    await asyncio.sleep(_flood_seconds(exc) + _FLOOD_PAD)
                    continue

                except Exception as exc:
                    results.append(f"❌ [{identifier}] — {str(exc)[:40]}")
                    break

            # Req 5: inter-leave pacing
            if idx < len(all_entities) - 1:
                await asyncio.sleep(_LEFT_INTER_DELAY)

        # I1 + v3.2.0: remove from ALL joined* folders (+ scoped legacy sweep) through the
        # shared cleanup. It never raises and reports failures instead of hiding them.
        # v3.2.15 (Phase 3): Use folder lock to prevent race with auto-leave loop
        folder_note = ""
        if left_entities:
            async with self._folder_lock:
                removed, _swept, failed = await _remove_left_from_folders(
                    client, left_entities, self.cfg.index, self._folder_cache
                )
            if removed:
                folder_note += f"\n📁 `{removed}` چت از فولدرهای joined حذف شد."
            if failed:
                folder_note += f"\n⚠️ پاکسازی `{failed}` فولدر ناموفق بود (جزئیات در لاگ)."

        report = ["--- نتایج ترک ---", *results, "------------------", *folder_note.split("\n")]
        await self._send_report(event, processing_msg, [line for line in report if line])

        if any_successful_left:
            # v3.2.2 (B-19): a reaction-triggered `left` arrives through
            # MockEvent, whose `message.id` is the deliberate placeholder 0
            # (see modules/_infra/bridge.py — a real id would make the reacted-to
            # message immune to its own reaction-triggered clear). Deleting
            # message id 0 is rejected by Telegram, so every reaction-
            # triggered `left` wrote a bogus ERROR line to the account log
            # ("safe_delete: permission denied — The specified message ID is
            # invalid"). There is no command message to delete in that case
            # anyway, so the call is simply skipped.
            command_msg_id = getattr(event.message, "id", 0) or 0
            if command_msg_id > 0:
                await safe_delete(client, event.chat_id, command_msg_id)
        self._log_debug(
            "[Account%d] Left completed: %d entities processed",
            self.cfg.index, len(all_entities)
        )


