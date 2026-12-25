"""
Userbot/modules/packages/join_left/leave.py
════════════════════════════════════════════════════════════════
Leaving every chat in the joined* folders and resetting the folders.

Used by the `folder` command (a full reset) and by the post-leave
cleanup path. Paced and FloodWait-aware, and every failure is counted
and logged rather than swallowed.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from telethon import errors
from telethon.tl.functions.messages import UpdateDialogFilterRequest
from telethon.tl.types import DialogFilter, InputPeerSelf, User

from Userbot.core.logging_setup import get_logger
from Userbot.helpers.utils import flood_seconds as _flood_seconds
from Userbot.helpers.utils import leave_dialog
from Userbot.modules.packages.join_left.const import (
    _FLOOD_PAD,
    _JOINED_FOLDER_NAME,
    _LEFT_INTER_DELAY,
    _LEFT_MAX_FW_RETRIES,
)
from Userbot.modules.packages.join_left.folders import (
    _create_joined_folder,
    _find_all_joined_folders,
    _folder_title,
    _get_folders,
    _invalidate_folder_cache,
    _peer_id,
    _remove_left_from_folders,
)

if TYPE_CHECKING:
    from telethon import TelegramClient

# Module-level logger — these are free functions, not methods of the
# Module class, so they have no `self._log` to write to.
log = get_logger(__name__)

# ── Folder reset helper ───────────────────────────────────────────────────────

async def _leave_and_reset_joined_folder(
    client: TelegramClient,
    account_index: int,
    cache: dict[int, tuple[float, list[DialogFilter]]],
) -> tuple[int, int, list[int]]:
    """
    Leave the groups and channels of every joined* folder, delete the folders
    that were fully handled and make sure the base 'joined' folder exists.

    A folder with a chat that could not be left is kept, holding that chat,
    so it stays visible and can be retried. Private chats are never deleted.

    Returns (left_count, failed_count, ids_of_left_chats).
    """
    folders    = await _get_folders(client, cache)
    all_joined = _find_all_joined_folders(folders)

    failed_count = 0
    left_ids: list[int] = []
    left_entities: list = []

    for folder in all_joined:
        peers = [p for p in (folder.include_peers or []) if not isinstance(p, InputPeerSelf)]
        folder_label = _folder_title(folder)
        folder_failed = False

        for idx, peer in enumerate(peers):
            pid = _peer_id(peer)
            if not pid:
                continue

            fw_retries = 0
            while True:
                try:
                    entity = await client.get_entity(peer)
                    if isinstance(entity, User):
                        break  # a private chat has no membership to leave
                    await leave_dialog(client, entity)
                    left_ids.append(pid)
                    left_entities.append(entity)
                    break
                except errors.UserNotParticipantError:
                    left_ids.append(pid)  # already left
                    left_entities.append(peer)
                    break
                except errors.FloodError as exc:
                    fw_retries += 1
                    if fw_retries > _LEFT_MAX_FW_RETRIES:
                        folder_failed = True
                        failed_count += 1
                        log.warning(
                            "[Account%d] Folder reset: FloodWait retry cap on peer id=%d "
                            "in '%s' — kept.", account_index, pid, folder_label,
                        )
                        break
                    await asyncio.sleep(_flood_seconds(exc) + _FLOOD_PAD)
                except Exception as exc:
                    folder_failed = True
                    failed_count += 1
                    log.warning(
                        "[Account%d] Folder reset: could not leave peer id=%d in '%s': %s: %s",
                        account_index, pid, folder_label, type(exc).__name__, exc,
                    )
                    break

            if idx < len(peers) - 1:
                await asyncio.sleep(_LEFT_INTER_DELAY)

        if folder_failed:
            continue
        try:
            await client(UpdateDialogFilterRequest(id=folder.id))  # no filter = delete
        except Exception as exc:
            log.warning(
                "[Account%d] Could not delete folder '%s': %s: %s",
                account_index, folder_label, type(exc).__name__, exc,
            )
        _invalidate_folder_cache(client, cache)

    # Removes the left chats from kept folders and sweeps legacy exclusions.
    await _remove_left_from_folders(client, left_entities, account_index, cache)

    remaining = _find_all_joined_folders(await _get_folders(client, cache))
    if not any(_folder_title(f).strip().lower() == _JOINED_FOLDER_NAME for f in remaining):
        await _create_joined_folder(client, account_index, cache, number=1)
    return len(left_ids), failed_count, left_ids
