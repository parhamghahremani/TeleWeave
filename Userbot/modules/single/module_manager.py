"""
Userbot/modules/single/module_manager.py
════════════════════════════════════════════════════════════════
Per-account control over modules_extra/ (Saved Messages only).

- `.extra`                — list extra modules and their status
- `.extra enable <name>`  — enable a module for this account
- `.extra disable <name>` — disable a module for this account
- `.extra info <name>`    — status, category and description

Uses only the public AccountLoader methods.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from Userbot.core.context import ModuleContext
from Userbot.modules._infra.base import Module, OwnerCommandModule
from Userbot.modules.single.module_manager_info import (
    category,
    desc,
    help_extra,
    help_text,
    name,
)


class ModuleManager(OwnerCommandModule):
    """Per-account enable/disable control for modules_extra/."""

    name = name
    category = category
    desc = desc
    help_text = help_text
    help_extra = help_extra
    _auto_delete_default_delay = 8.0

    def __init__(self, context: ModuleContext) -> None:
        super().__init__(context)
        self._router.register(".extra", handler=self._cmd_extra)

    # ── `.extra` dispatcher ──────────────────────────────────────────────────

    async def _cmd_extra(self, event) -> None:
        parts = (event.raw_text or "").strip().split()
        if len(parts) == 1:
            await self._show_list(event)
            return

        sub = parts[1].lower()
        arg = parts[2].lower() if len(parts) > 2 else None

        if sub == "enable" and arg:
            await self._do_enable(event, arg)
        elif sub == "disable" and arg:
            await self._do_disable(event, arg)
        elif sub == "info" and arg:
            await self._show_info(event, arg)
        else:
            await self._safe_edit_with_auto_delete(
                event,
                "❌ **استفاده:**\n"
                "`.extra` | لیست ماژول‌های اضافی\n"
                "`.extra enable <name>` | فعال‌سازی\n"
                "`.extra disable <name>` | غیرفعال‌سازی\n"
                "`.extra info <name>` | جزئیات\n",
            )

    # ── Subcommands ───────────────────────────────────────────────────────────

    async def _show_list(self, event) -> None:
        """`.extra` — list every available extra module with ✅/❌ status."""
        loader = self._get_loader()
        if loader is None:
            await self._safe_edit(event, "خطا: loader در دسترس نیست.")
            return

        available = loader.list_available_extra()
        if not available:
            await self._safe_edit_with_auto_delete(
                event,
                "ℹ️ هیچ ماژول اضافه‌ای در `modules_extra/` یافت نشد.",
            )
            return

        lines = [f"📦 **ماژول‌های اضافی ({len(available)}):**\n"]
        for stem in available:
            if not loader.is_extra_enabled(stem):
                mark = "❌"
            else:
                # Enabled but not loaded means the load failed.
                mark = "✅" if loader.get_module(stem) else "❗"
            lines.append(f"{mark} `{stem}`")
        lines.append("")
        lines.append("جزئیات: `.extra info <name>`")

        await self._safe_edit_with_auto_delete(event, "\n".join(lines), delay=15.0)
        self._log_debug("[Account%d] .extra (list) executed", self.cfg.index)

    async def _do_enable(self, event, name: str) -> None:
        """`.extra enable <name>` — enable + load immediately."""
        loader = self._get_loader()
        if loader is None:
            await self._safe_edit(event, "خطا: loader در دسترس نیست.")
            return

        ok, message = loader.enable_extra_module(name)
        icon = "✅" if ok else "❌"
        await self._safe_edit_with_auto_delete(event, f"{icon} {message}")
        self._log_info("[%d] .extra enable %s -> %s", self.cfg.index, name, ok)

    async def _do_disable(self, event, name: str) -> None:
        """`.extra disable <name>` — teardown + disable immediately."""
        loader = self._get_loader()
        if loader is None:
            await self._safe_edit(event, "خطا: loader در دسترس نیست.")
            return

        ok, message = loader.disable_extra_module(name)
        icon = "✅" if ok else "❌"
        await self._safe_edit_with_auto_delete(event, f"{icon} {message}")
        self._log_info("[%d] .extra disable %s -> %s", self.cfg.index, name, ok)

    async def _show_info(self, event, name: str) -> None:
        """`.extra info <name>` — status + category/desc if currently loaded."""
        loader = self._get_loader()
        if loader is None:
            await self._safe_edit(event, "خطا: loader در دسترس نیست.")
            return

        available = loader.list_available_extra()
        if name not in available:
            await self._safe_edit_with_auto_delete(
                event, f"❌ ماژول `{name}` در `modules_extra/` یافت نشد."
            )
            return

        enabled = loader.is_extra_enabled(name)
        info = loader.get_extra_info(name)

        lines = [
            f"ℹ️ **اطلاعات ماژول `{name}`:**\n",
            f"• وضعیت: {'✅ فعال' if enabled else '❌ غیرفعال'}",
            f"• دسته: `{info.get('category', 'general')}`",
            f"• توضیح: {info.get('desc') or '—'}",
        ]
        if enabled and loader.get_module(name) is None:
            lines.append(
                "• ❗ فعال است اما لود نشده — لاگ را بررسی کنید و دوباره "
                f"`.extra enable {name}` را بزنید."
            )

        await self._safe_edit_with_auto_delete(event, "\n".join(lines), delay=12.0)


def create_module(context: ModuleContext) -> Module:
    return ModuleManager(context)
