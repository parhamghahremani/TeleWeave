"""
Userbot/modules/single/help_handler.py
════════════════════════════════════════════════════════════════
Category-based help, built from the loaded modules themselves.

Commands (Saved Messages only):
- help          — compact list
- help <module> — details of one module
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import difflib

from telethon import errors

from Userbot.core.context import ModuleContext
from Userbot.modules._infra.base import Module, OwnerCommandModule
from Userbot.modules.single.help_handler_info import (
    category,
    desc,
    help_extra,
    help_text,
    name,
)

#: (category_key, display_label)
CATEGORIES: list[tuple[str, str]] = [
    ("cleaning",  "پاک‌سازی"),
    ("forward",   "فوروارد"),
    ("info",      "اطلاعات"),
    ("social",    "عضویت و ترک"),
    ("reaction",  "Reaction"),
    ("system",    "سیستم"),
    ("general",   "عمومی"),
]

#: Set of valid category keys — derived from CATEGORIES so the two never
#: drift apart. Used to detect a module whose `category` attribute doesn't
#: match any known key (see _show_compact_help's grouping loop below).
_VALID_CATEGORY_KEYS: frozenset[str] = frozenset(key for key, _ in CATEGORIES)

# Telegram rejects messages over ~4096 chars; leave room for markup.
_MAX_HELP_CHUNK = 3500


class HelpHandler(OwnerCommandModule):
    """Category-based help system with dynamic reading from modules."""

    name = name
    category = category
    desc = desc
    help_text = help_text
    help_extra = help_extra

    def __init__(self, context: ModuleContext) -> None:
        super().__init__(context)
        self._router.register("help", handler=self._cmd_help)

    async def _cmd_help(self, event) -> None:
        parts = (event.raw_text or "").lower().split()
        if len(parts) == 1:
            await self._show_compact_help(event)
        else:
            await self._show_module_help(event, parts[1])

    # ── Compact help (main `help` command) ─────────────────────────────────

    async def _show_compact_help(self, event) -> None:
        """Build and display the category-based compact help output."""
        loader = self._get_loader()
        if loader is None:
            await self._send_help(event, "خطا: loader در دسترس نیست.")
            return

        total_commands = 0
        visible_modules = 0
        grouped: dict[str, list[tuple[str, str, str]]] = {}

        for stem in loader.list_modules():
            instance = loader.get_module(stem)
            if instance is None:
                continue

            help_text = getattr(instance, "help_text", "") or ""

            if not help_text.strip():
                continue

            cat_key = getattr(instance, "category", "general") or "general"
            desc = getattr(instance, "desc", "") or ""

            if cat_key not in _VALID_CATEGORY_KEYS:
                self._log_warning(
                    "Module '%s' has unrecognized category '%s' — showing "
                    "under 'general' instead. Valid categories: %s",
                    stem, cat_key, ", ".join(k for k, _ in CATEGORIES),
                )
                cat_key = "general"
            elif cat_key == "general" and "category" not in type(instance).__dict__:
                # Inherited default, not a deliberate choice.
                self._log_warning(
                    "Module '%s' has no `category` set — defaulting to "
                    "'general' ('عمومی'). Set `category` on its Module "
                    "subclass to place it in a more specific group.",
                    stem,
                )

            grouped.setdefault(cat_key, []).append((stem, desc, help_text.strip()))
            visible_modules += 1
            total_commands += help_text.count("•")

        lines = [
            "راهنمای Userbot",
            "━" * 20,
            f"ماژول‌ها: {visible_modules} | دستورات: {total_commands}",
            "",
        ]
        for cat_key, cat_label in CATEGORIES:
            items = grouped.get(cat_key)
            if not items:
                continue
            lines += [cat_label, ""]
            for stem, module_desc, module_help in items:
                lines += [f"{stem} | {module_desc}", module_help, ""]
        lines += [
            "━" * 20,
            "برای جزئیات: `help <نام ماژول>`",
            "مثال: `help clearer` یا `help join_left`",
        ]
        await self._send_help(event, "\n".join(lines))

    # ── Module help (`help <module>`) ──────────────────────────────────────

    async def _show_module_help(self, event, query: str) -> None:
        """Display detailed help for a specific module."""
        loader = self._get_loader()
        if loader is None:
            await self._send_help(event, "خطا: loader در دسترس نیست.")
            return

        instance = loader.get_module(query)
        if instance is None:
            if query in loader.list_available_extra():
                if loader.is_extra_enabled(query):
                    text = f"❗ ماژول `{query}` فعال است اما لود نشده — لاگ را بررسی کنید."
                else:
                    text = (
                        f"⚠️ ماژول `{query}` غیرفعال است.\n"
                        f"برای فعال‌سازی: `.extra enable {query}`"
                    )
                await self._send_help(event, text)
                return

            matches = self._fuzzy_search(query, loader.list_modules())
            if not matches:
                # Probably a personal note such as "help me": do not overwrite it.
                self._log_info("help: no module resembles the query — message left as is.")
                return
            suggestions = "، ".join(f"`{m}`" for m in matches)
            await self._send_help(
                event,
                f"ماژول `{query}` یافت نشد.\n\n"
                f"شاید منظورتان این بود:\n{suggestions}\n\n"
                f"برای لیست کامل: `help`",
            )
            return

        extra = (getattr(instance, "help_extra", "") or "").strip()
        short = (getattr(instance, "help_text", "") or "").strip()
        if extra:
            await self._send_help(event, instance.help_extra)
        elif short:
            await self._send_help(event, f"{query}\n\n{short}")
        else:
            await self._send_help(event, f"ماژول `{query}` اطلاعات تکمیلی ندارد.")

    @staticmethod
    def _fuzzy_search(query: str, candidates: list[str]) -> list[str]:
        """Up to five module names resembling *query*."""
        query = query.lower()
        # Very short substrings ("me", "a") match nearly anything.
        if len(query) >= 3:
            hits = [c for c in candidates if query in c.lower()]
            if hits:
                return hits[:5]
        return difflib.get_close_matches(query, candidates, n=5, cutoff=0.6)

    # ── Sending ────────────────────────────────────────────────────────────

    async def _send_help(self, event, text: str) -> None:
        """
        Edit the command message with the first chunk and send the rest.

        If the edit fails, everything is sent as new messages so that `help`
        never fails silently.
        """
        chunks = self._split_help_chunks(text)
        if not chunks:
            return
        try:
            await event.edit(chunks[0])
        except errors.MessageNotModifiedError:
            # Already displayed; still send the follow-up chunks.
            pass
        except Exception as exc:
            self._log_warning(
                "help: edit of the command message failed (%s) — re-sending "
                "the output as new messages.", exc,
            )
            try:
                for chunk in chunks:
                    await event.respond(chunk)
            except Exception as exc2:
                self._log_error("help: failed to send help output: %s", exc2)
            return

        for chunk in chunks[1:]:
            try:
                await event.respond(chunk)
            except Exception as exc:
                self._log_error("help: failed to send follow-up part: %s", exc)

    @staticmethod
    def _split_help_chunks(text: str, limit: int = _MAX_HELP_CHUNK) -> list[str]:
        """
        Split *text* into pieces of at most *limit* characters, preferring
        line boundaries; a hard character slice is the last resort for a
        single pathological line. Joining the pieces back with ``"\\n"``
        reproduces *text* exactly — no separators are dropped or invented.
        """
        chunks: list[str] = []
        current = ""
        for line in text.split("\n"):
            candidate = f"{current}\n{line}" if current else line
            if len(candidate) > limit and current:
                chunks.append(current)
                current = line
            else:
                current = candidate
        if current:
            chunks.append(current)

        hardened: list[str] = []
        for chunk in chunks:
            while len(chunk) > limit:
                hardened.append(chunk[:limit])
                chunk = chunk[limit:]
            if chunk:
                hardened.append(chunk)
        return hardened


def create_module(context: ModuleContext) -> Module:
    return HelpHandler(context)
