"""
Userbot/modules/router.py
════════════════════════════════════════════════════════════════
CommandRouter — small, declarative first-token command dispatch.

Every module in the original codebase re-implemented the same shape
by hand: a set/frozenset of recognized command strings, a
`text.split()` + lowercase-first-token check, and a local dict
mapping command -> handler method (system.py's `_OWNER_COMMANDS` +
`dispatch` dict is the clearest example; help_handler.py does the
same thing with a single literal instead of a dict). This class
lifts that repeated shape into one place without changing what it
does: it is still exactly "lowercase the first whitespace-separated
token, look it up, call the handler" — no argument parsing, no
middleware pipeline, nothing the original modules didn't already do
by hand.

Deliberately NOT included, to avoid re-introducing complexity the
original code never had:
- No automatic "outgoing message" / "Saved Messages only" / "owner"
  gating. Different modules apply different gates (help_handler and
  system.py both restrict to Saved Messages; whois_handler works in
  any chat per the README) — that decision stays in each module,
  exactly as before, applied before or inside the handler it calls.
- No argument parsing beyond the first token. Modules that need to
  inspect the remaining tokens (help_handler's `help <module>`,
  clearer's `clear <type> <scope>`, etc.) still do that themselves,
  exactly as before.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

CommandHandler = Callable[[Any], Awaitable[None]]
CommandGuard = Callable[[Any], Awaitable[bool]]


class CommandRouter:
    """
    Maps lowercase first-token command strings to async handlers.

    Usage (mirrors the original system.py dispatch dict exactly, just
    built once in setup() instead of rebuilt on every message)::

        router = CommandRouter()
        router.register(".modules", self._cmd_modules)
        router.register(".account", self._cmd_account)
        ...

        async def _on_outgoing(self, event) -> None:
            if not await self._is_owner_saved(event):
                return
            await router.dispatch(event)
    """

    def __init__(self) -> None:
        self._routes: dict[str, CommandHandler] = {}

    def register(self, *commands: str, handler: CommandHandler) -> None:
        """
        Register *handler* for one or more commands (case-insensitive).

        Raises ValueError if no command is given or one is already taken;
        nothing is registered in that case.
        """
        keys = [cmd.lower() for cmd in commands]
        if not keys:
            raise ValueError("register() requires at least one command")
        taken = sorted({k for k in keys if k in self._routes or keys.count(k) > 1})
        if taken:
            raise ValueError(f"command(s) already registered: {', '.join(taken)}")
        for key in keys:
            self._routes[key] = handler

    def resolve(self, text: str) -> CommandHandler | None:
        """Return the handler for the first token of *text*, or None."""
        parts = (text or "").split(maxsplit=1)
        return self._routes.get(parts[0].lower()) if parts else None

    async def dispatch(self, event, *, guard: CommandGuard | None = None) -> None:
        """
        Call the handler matching ``event.raw_text``, if any.

        *guard* is awaited only after a command matched, so ordinary
        messages never pay for the permission check.
        """
        handler = self.resolve(getattr(event, "raw_text", ""))
        if handler is None:
            return
        if guard is not None and not await guard(event):
            return
        await handler(event)


__all__ = ["CommandRouter", "CommandHandler", "CommandGuard"]
