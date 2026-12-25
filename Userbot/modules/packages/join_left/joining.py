"""
Userbot/modules/packages/join_left/joining.py
════════════════════════════════════════════════════════════════
Joining ONE chat, per identifier kind.

Each function returns a JoinOutcome, or raises: FloodError so the
caller can wait and retry, anything else as a failed join.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from dataclasses import dataclass

from telethon import TelegramClient, errors
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
from telethon.tl.types import Channel, ChatInviteAlready, User

from Userbot.modules.packages.join_left.folders import _unwrap_join_result


@dataclass(slots=True)
class JoinOutcome:
    status: str            # "joined" | "already" | "webview" | "user" | "unparsable"
    label: str             # shown when there is no chat title
    join_type: str         # picks the icon and the delay
    entity: object = None


def is_already_member(exc: Exception) -> bool:
    return (isinstance(exc, errors.UserAlreadyParticipantError)
            or "already a part" in str(exc).lower())


async def invite_chat(client: TelegramClient, invite_hash: str):
    """The chat behind an invite we are already a member of, or None."""
    try:
        result = await client(CheckChatInviteRequest(invite_hash))
    except errors.FloodError:
        raise
    except Exception:
        return None
    return result.chat if isinstance(result, ChatInviteAlready) else None


async def _join_channel(client, input_peer, fetch, label: str, join_type: str) -> JoinOutcome:
    try:
        raw = await client(JoinChannelRequest(input_peer))
    except Exception as exc:
        if not is_already_member(exc):
            raise
        return JoinOutcome("already", label, join_type, await fetch())
    entity, is_webview = _unwrap_join_result(raw)
    if is_webview:
        return JoinOutcome("webview", label, join_type)
    return JoinOutcome("joined", label, join_type, entity or await fetch())


async def join_username(
    client: TelegramClient, username: str, join_type: str = "username", label: str | None = None,
) -> JoinOutcome:
    handle = f"@{username}"
    input_peer = await client.get_input_entity(handle)
    return await _join_channel(
        client, input_peer, lambda: client.get_entity(handle), label or handle, join_type,
    )


async def join_channel_id(client: TelegramClient, channel_id: int) -> JoinOutcome:
    try:
        input_peer = await client.get_input_entity(int(f"-100{channel_id}"))
    except Exception:
        input_peer = await client.get_input_entity(channel_id)
    return await _join_channel(
        client, input_peer, lambda: client.get_entity(input_peer), str(channel_id), "channel_id",
    )


async def join_numeric_id(client: TelegramClient, chat_id: int) -> JoinOutcome:
    entity = await client.get_entity(chat_id)
    label = str(chat_id)
    if isinstance(entity, User):
        return JoinOutcome("user", label, "numeric_id")
    if not isinstance(entity, Channel):
        return JoinOutcome("joined", label, "numeric_id", entity)

    async def resolved():
        return entity

    input_peer = await client.get_input_entity(entity)
    return await _join_channel(client, input_peer, resolved, label, "numeric_id")


async def join_invite(
    client: TelegramClient,
    link: str,
    invite_hash: str,
    username: str | None,
) -> JoinOutcome:
    """
    Join through an invite link. When the invite's public *username* is
    known it is used first, falling back to the invite hash.
    """
    join_type = "invite_link"
    if username:
        try:
            return await join_username(client, username, "invite_with_username")
        except errors.FloodError:
            raise
        except Exception:
            join_type = "invite_direct"

    try:
        raw = await client(ImportChatInviteRequest(invite_hash))
    except Exception as exc:
        if not is_already_member(exc):
            raise
        entity = await invite_chat(client, invite_hash)
        if entity is None and username:
            entity = await client.get_entity(f"@{username}")
        return JoinOutcome("already", link, join_type, entity)
    entity, is_webview = _unwrap_join_result(raw)
    if is_webview:
        return JoinOutcome("webview", link, join_type)
    return JoinOutcome("joined", link, join_type, entity)
