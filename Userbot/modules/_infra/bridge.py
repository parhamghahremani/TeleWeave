"""
Userbot/modules/bridge.py
════════════════════════════════════════════════════════════════
MockEvent — the "Simple Bridge layer" between reaction-triggered
commands and the normal Telethon NewMessage event handlers.

This was previously a private class (`_MockEvent`) defined inline in
reaction_commands.py. It is lifted here unchanged in behavior because
it is a genuine bridge/adapter: it makes a reaction trigger look
enough like a real Telethon `NewMessage.Event` that the *exact same*
handler methods in clearer.py, join_left.py, info_handler.py, and
whois_handler.py can be invoked directly — no send_message() round
trip through the event loop, no duplicate command-parsing logic.

Compatibility surface (unchanged from the original):
- clearer.py     → event.raw_text, event.message.id, event.edit()/delete()
- join_left.py   → event.is_reply, get_reply_message(), event.edit() for
                   live progress updates, event.message.message for
                   entity extraction
- info_handler   → get_reply_message()
- whois_handler  → get_reply_message(), get_chat()

Design decisions (unchanged from the original _MockEvent):
- When `target_msg` is provided, `is_reply` is True and
  `get_reply_message()` returns it (needed by join_left, info, whois).
- `edit()` sends a new progress message on its first call, then edits
  that same message on subsequent calls — mirrors how join_left uses
  repeated `event.edit()` calls for live progress updates.
- `message.message` / `message.text` are both set to `raw_text` so
  `join_left._collect_entities()` can extract entities from the
  command text exactly as it would from a real message.
- `delete()` removes the progress message, if one was ever created.

v3.0.8 fix: a real Telethon `NewMessage.Event` exposes `is_private` /
`is_group` / `is_channel` (proxied through to the underlying `Message`
via `ChatGetter`, itself resolved from `Message.peer_id`). `MockEvent`
never had these at all — no attributes, and no `__getattr__` fallback
the way the real event class has. `clearer.py`'s `_run_clear` reads
`event.is_private` unconditionally, so every reaction-triggered `clear`
command raised `AttributeError` inside the direct-invocation try block
in `reaction_commands.py`, which silently fell back to `send_message`
every single time — never actually exercising the "Direct Module
Invocation" path the architecture was built around for this, the most
commonly reaction-mapped command.

Fix: the three flags are now constructor parameters, supplied by the
caller (`reaction_commands.py`), which already classifies the chat
type once per reaction event as part of its own scope-filtering gate
(Gate 2) — so populating these costs no additional API calls beyond
what the caller was already doing for its own purposes; MockEvent
itself performs no classification and makes no network calls.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from dataclasses import dataclass

from telethon import TelegramClient, errors
from telethon.tl.types import Message, MessageReplyHeader

from Userbot.core.logging_setup import get_logger

_log = get_logger(__name__)


@dataclass(slots=True)
class _MockMessage:
    """The parts of a real Message that handlers read directly."""
    id: int
    message: str
    reply_to: MessageReplyHeader | None = None
    target: Message | None = None

    async def get_reply_message(self):
        return self.target


class MockEvent:
    """NewMessage-event-shaped wrapper around a command string."""

    def __init__(
        self,
        client: TelegramClient,
        chat_id: int,
        target_msg_id: int,
        raw_text: str,
        target_msg: Message | None = None,
        *,
        is_private: bool,
    ) -> None:
        self.client = client
        self.chat_id = chat_id
        self.raw_text = raw_text
        self._target_msg_id = target_msg_id
        self._target_msg = target_msg
        self.is_reply = target_msg is not None
        # Required on purpose: a wrong True makes `clear` drop its
        # own-messages-only filter.
        self.is_private = is_private
        self.message = _MockMessage(
            id=0,
            message=raw_text,
            reply_to=(
                MessageReplyHeader(reply_to_msg_id=target_msg_id)
                if target_msg is not None else None
            ),
            target=target_msg,
        )
        self._progress_msg = None

    async def _send(self, text: str, *, reply_to: int | None = None, **kwargs):
        """Send to the chat, or to Saved Messages if the chat refuses."""
        try:
            return await self.client.send_message(
                self.chat_id, text, reply_to=reply_to, **kwargs
            )
        except errors.FloodWaitError:
            raise
        except Exception as exc:
            _log.warning(
                "MockEvent: cannot send to chat %s (%s); using Saved Messages.",
                self.chat_id, exc,
            )
            return await self.client.send_message("me", text, **kwargs)

    async def edit(self, text: str, **kwargs):
        """Create or update the progress message and return it."""
        if self._progress_msg is None:
            self._progress_msg = await self._send(
                text, reply_to=self._target_msg_id, **kwargs
            )
        else:
            await self._progress_msg.edit(text, **kwargs)
        return self._progress_msg

    async def delete(self) -> None:
        """Delete the progress message, if one exists."""
        msg, self._progress_msg = self._progress_msg, None
        if msg is not None:
            try:
                await msg.delete()
            except Exception as exc:
                _log.debug("MockEvent.delete failed: %s", exc)

    async def respond(self, text: str, **kwargs):
        """Send a new message."""
        return await self._send(text, **kwargs)

    async def get_reply_message(self):
        """Return the message that was reacted to."""
        return self._target_msg

    async def get_chat(self):
        """Return the chat entity, or None if it cannot be resolved."""
        try:
            return await self.client.get_entity(self.chat_id)
        except Exception as exc:
            _log.debug("MockEvent.get_chat failed: %s", exc)
            return None


__all__ = ["MockEvent"]