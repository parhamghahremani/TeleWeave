"""
Userbot/core/context.py
════════════════════════════════════════════════════════════════
ModuleContext — everything a Module needs, assembled once by the
composition root and passed into every module's constructor.

This is the mechanism behind constructor injection for the plugin layer:
every module receives the exact same ModuleContext shape, whether or not
it uses every field. That uniformity lets the loader instantiate any
module identically, and lets a new module author import one type instead
of guessing which globals happen to be needed.

The context itself is frozen (its fields cannot be rebound), but the two
registries it carries are deliberately mutable, shared, thread-safe
objects — see registry.py.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from dataclasses import dataclass

from Userbot.config.models import AccountConfig, Settings
from Userbot.core.registry import AccountLoaderRegistry, AccountRegistry


@dataclass(frozen=True, slots=True)
class ModuleContext:
    """
    Bundle of everything a plugin module may depend on.

    Attributes:
        cfg:              This account's own immutable AccountConfig.
        settings:         Global runtime settings (the Settings object built by
                          config.loader.load_settings()). Modules read the
                          values they need from here instead of module-level
                          globals; clearer.py and auto_clearer.py use
                          ``history_limit``.
        loader_registry:  Application-scoped account-index -> AccountLoader map.
                          Deliberately cross-account, not per-account — see
                          registry.py (system.py's `.stats` command reports on
                          every running account, not just its own).
        account_registry: Application-scoped, mutable registry of every
                          configured AccountConfig, added to / removed from at
                          runtime by the account-management flows.
    """
    cfg: AccountConfig
    settings: Settings
    loader_registry: AccountLoaderRegistry
    account_registry: AccountRegistry


__all__ = ["ModuleContext"]
