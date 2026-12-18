"""
Userbot/app/composition_root.py
════════════════════════════════════════════════════════════════
The Composition Root.

This is the ONE place in the whole application allowed to construct
the application-scoped singletons (AccountLoaderRegistry,
AccountRegistry) and wire them into everything that needs them. Every
other file in the project receives these through constructor injection
— nothing outside this module ever does `SomeRegistry()` for the
shared instances.

v3.0.11: this used to also construct an application-scoped `EventBus`
and `PluginMetadataStore` here. Both were removed after a full-repo
audit found neither had any real consumer — see core/registry.py and
core/reconnector.py's docstrings for the detailed reasoning.

Startup order (unchanged from the original main.py's _main(), just
now made explicit rather than split between "module import time" and
"_main() body"):
1. Build Paths from the Userbot/ package directory.
2. Load Settings (.env + environment variables).
3. Discover accounts (exits with a descriptive error if none are valid
   — same behavior, same messages, as the original config.py).
4. Ensure runtime directories exist (including every account's
   settings_dir).
5. Configure root logging.
6. Build the application-scoped registries + event bus.

`start_account()` reproduces the original `_start_account()` exactly:
build client → load modules → connect with retry → verify auth →
run reconnector + hot-reload watcher concurrently.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from loguru import logger as _loguru_core

from Userbot import __version__
from Userbot.config.loader import (
    discover_accounts,
    load_connection_settings,
    load_settings,
)
from Userbot.config.models import AccountConfig, ConnectionSettings, Paths, Settings
from Userbot.core import logging_setup
from Userbot.core.context import ModuleContext
from Userbot.core.loader import AccountLoader
from Userbot.core.reconnector import AccountReconnector
from Userbot.core.registry import AccountLoaderRegistry, AccountRegistry
from Userbot.core.telegram_client import AccountClient
from Userbot.core.connection_manager import get_connection_manager, compute_auth_key_fingerprint
from Userbot.core.session_rotator import SessionRotator, SessionRotatorConfig
from Userbot.core.session_store import SessionStore
from Userbot.core.creation_breaker import CreationBreaker
from Userbot.core.health_monitor import HealthMonitor

log: logging.Logger


class CompositionRoot:
    """
    Builds and owns the application's full object graph.

    Usage::

        root = CompositionRoot(userbot_package_dir)
        root.bootstrap()
        await root.start_account(some_account_cfg)   # one account
    """

    def __init__(self, userbot_dir: Path) -> None:
        self.paths: Paths = Paths.from_base(userbot_dir)

        # Populated by bootstrap():
        self.settings: Settings | None = None
        # v3.2.7: the single system-wide connection mode (direct/socks5/cf),
        # loaded from data/connection.json. Missing file → direct (the exact
        # pre-3.2.7 behavior) — see config/loader.load_connection_settings().
        self.connection_settings: ConnectionSettings | None = None
        self.account_registry: AccountRegistry | None = None

        # Application-scoped singletons — constructed once, right here.
        self.loader_registry: AccountLoaderRegistry = AccountLoaderRegistry()

    def bootstrap(self) -> logging.Logger:
        """
        Load configuration, discover accounts, prepare directories, and
        configure logging. Must be called exactly once, before anything
        else. Returns the root logger for convenience.

        Exits the process (via config.loader.discover_accounts()) with a
        descriptive message if no valid accounts are configured — same
        behavior as the original config.py's module-level _load_accounts().
        """
        global log

        # Load .env from project root (parent of userbot/) so a single .env serves the whole project
        project_root = self.paths.base.parent
        self.settings = load_settings(env_file=project_root / ".env")
        # v3.2.7: load the system-wide connection mode right after Settings —
        # both are read once at bootstrap; every client built afterwards
        # (per-account AND login/verify) goes through this single instance.
        # Loaded before paths.ensure() since data/ may not exist yet on a
        # fresh install; load_connection_settings() treats that as "direct".
        self.connection_settings = load_connection_settings(self.paths)
        self.account_registry = AccountRegistry(discover_accounts(self.paths))

        # Same call shape as the original config.ensure_dirs([acc.settings_dir
        # for acc in config.ACCOUNTS]) — create every base directory plus each
        # account's own settings directory.
        self.paths.ensure(
            extra_dirs=[acc.settings_dir for acc in self.account_registry.all()]
        )

        logging_setup.setup(
            log_level=self.settings.log_level,
            terminal_level=self.settings.terminal_log_level,
            log_file=str(self.paths.logs / "main.log"),
        )
        log = logging_setup.get_logger(__name__)

        self._log_startup_banner()
        return log

    def _log_startup_banner(self) -> None:
        log.info("=" * 65)
        log.info("Multi-Account Userbot_own v%s starting…", __version__)
        # v3.2.7: always log the active connection mode — when a user is
        # debugging "why can't it connect", the first thing to know is
        # which route was actually taken. describe() is one human line.
        log.info(
            "Connection mode: %s", self.connection_settings.describe(),
        )
        log.info("Accounts : %d", len(self.account_registry))
        for acc in self.account_registry.all():
            log.info(
                "  [%d] phone=%-16s  api_id=%s",
                acc.index, acc.phone or "N/A", acc.api_id,
            )
        log.info("Log dir  : %s", self.paths.logs)

        # v3.1.10: this used to advertise "Ctrl+R=restart" (Windows) and
        # "SIGUSR1=restart (pkill -SIGUSR1 -f main.py)" (Unix/Termux). Both
        # were implemented by app/restart.py, which v3.0.4 deleted (see
        # CHANGELOG) — nothing handles either any more. The SIGUSR1 hint was
        # worse than stale, it was a trap: with no handler installed, that
        # signal's default action is to terminate the process, so following
        # the banner killed the bot outright — no graceful shutdown, no
        # restart. The signals that ARE handled are Ctrl+C / SIGINT and
        # SIGTERM (app/application.py); a restart is "stop, then start again".
        log.info("Shortcuts: Ctrl+C=exit")

        log.info("=" * 65)

    def build_module_context(self, acc_cfg: AccountConfig) -> ModuleContext:
        """Build the ModuleContext every plugin for this account will receive."""
        return ModuleContext(
            cfg=acc_cfg,
            settings=self.settings,
            loader_registry=self.loader_registry,
            account_registry=self.account_registry,
        )

    # ── Per-account runner (unified — all accounts equal) ────────────────

    async def start_account(self, acc_cfg: AccountConfig) -> None:
        """
        Build, load modules, connect, and run a single account until cancelled.

        All accounts are equal — no special-casing for account #1.
        File watchers are set up independently by Application before this runs.

        Order is critical:
        1. Build TelegramClient with direct connection
        2. Load modules (register handlers on client object, not connection)
        3. Connect to Telegram with retry logic
        4. Start reconnector (which monitors and recovers if connection drops)

        v3.1.9: the whole method body (after registering the per-account
        file handler) runs inside `logger.contextualize(account=...)`.
        This is the *entry point* for that context — every log record
        emitted anywhere in this account's task tree from here on,
        including inside AccountLoader, AccountReconnector, and every
        module's `_log_info`/`_log_warning`/etc., automatically carries
        `extra["account"] == acc_cfg.index`, which is what
        `logging_setup.add_account_handler()`'s per-account file filter
        matches on exactly (previously a fragile substring test on the
        logger's *name* — see CHANGELOG v3.1.9).

        `log` below is a per-account logger obtained from
        `get_logger(f"composition_root.account{N}")` — a local name
        that shadows the module-level `log` (bound to the single shared
        "Userbot.app.composition_root" name used by
        `_log_startup_banner()`, which genuinely runs before any account
        exists) for the rest of this method only. This is a v3.1.9
        hotfix: the first cut of this change removed the old manual
        `"[%s]" % label` text prefix but kept using the *shared*
        module-level `log`, whose bound name is identical for every
        account — so two accounts' "Connected to Telegram." /
        "Disconnected." lines became genuinely indistinguishable in the
        console/file output (the account index only lived in the
        invisible `contextualize()` context, not in anything rendered).
        A per-account logger name here restores unambiguous console
        attribution the same way `loader.account{N}` and
        `reconnector.account{N}` already do, without reintroducing a
        manual text prefix.
        """
        logging_setup.add_account_handler(
            account_index=acc_cfg.index,
            log_file=acc_cfg.log_file,
            log_level=self.settings.log_level,
        )

        # v3.1.9 hotfix: per-account logger, not the shared module-level
        # `log` — see the docstring above for why. This shadows `log` for
        # the remainder of this method only; `_log_startup_banner()` and
        # anything else using the shared logger elsewhere is unaffected.
        log = logging_setup.get_logger(f"composition_root.account{acc_cfg.index}")

        with _loguru_core.contextualize(account=acc_cfg.index):
            # Step 1: Build client via ConnectionManager (Phase 2 F-04)
            # v3.2.7: every account's client is built with the one
            # system-wide connection mode — never per-account.
            ac = AccountClient(acc_cfg, self.connection_settings)

            # Step 2: Load modules on the (not-yet-connected) client.
            # Telethon registers handlers on the client object, not the
            # connection, so this is safe before connect(). It also closes
            # the race window where a message arrives between connect() and
            # load_all().
            # We need a client object for module registration even before connect
            temp_client = ac.build()
            context = self.build_module_context(acc_cfg)
            # v3.1.0: second, optional root for per-account enable/disable
            # plugins. Everything else about the extra-module system —
            # enabled_modules.json's path, watching it for external edits,
            # the enabled-set cache — is self-contained inside AccountLoader;
            # this is the only line composition_root.py needed to change.
            loader = AccountLoader(context, self.paths.modules, self.paths.modules_extra)
            loader.load_all(temp_client)
            self.loader_registry.register(acc_cfg.index, loader)

            # Step 3: Connect via ConnectionManager (Phase 2 F-04, F-11)
            # This enforces single-owner-per-auth-key and handles partial connect cleanup
            log.info("[Account%d] Connecting via SessionConnectionManager...", acc_cfg.index)
            max_initial_attempts = 5
            for attempt in range(1, max_initial_attempts + 1):
                try:
                    client = await ac.build_async()
                    break
                except (ConnectionError, OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as exc:
                    if attempt >= max_initial_attempts:
                        log.error(
                            "Managed initial connection failed after %d attempts: %s",
                            max_initial_attempts, exc,
                        )
                        raise
                    delay = min(2 ** attempt, 10)
                    log.warning(
                        "Managed initial connection attempt %d/%d failed (%s); retrying in %ds",
                        attempt, max_initial_attempts, type(exc).__name__, delay,
                    )
                    await asyncio.sleep(delay)
                    # A failed connect may leave the Client internally unusable.
                    # Rebuild and move handlers before retrying; the next attempt
                    # still goes exclusively through ConnectionManager.
                    temp_client = ac.build()
                    loader.reattach(temp_client)
            else:  # Defensive: the loop must either break or raise.
                raise RuntimeError("Managed initial connection attempts exhausted")

            if client is not temp_client:
                loader.reattach(client)
            log.info("Connected to Telegram via the managed connection path.")

            # Step 4: Set up session rotation infrastructure FIRST (needed for health updates)
            log.info("[Account%d] Session rotation mandatory — initializing SessionRotator", acc_cfg.index)
            session_store = SessionStore(acc_cfg.account_dir, acc_cfg.index)
            rot_config = SessionRotatorConfig()  # Uses env vars with defaults
            # Real implementations - CreationBreaker also reads from env
            breaker = CreationBreaker()
            health_monitor = HealthMonitor(acc_cfg.account_dir, acc_cfg.index, session_store, breaker)

            # Load persisted breaker state
            doc = await session_store.load()
            if doc and doc.breaker:
                breaker.load_state(doc.breaker)

            # Verify authorization (only if connected)
            if client.is_connected():
                try:
                    if not await asyncio.wait_for(client.is_user_authorized(), timeout=10.0):
                        log.warning("Not authorized — session may be invalid.")
                    else:
                        # Successfully connected and authorized — mark active session as healthy
                        log.info("[Account%d] Successfully connected — marking active session healthy", acc_cfg.index)
                        await session_store.mark("active", "healthy")
                        await health_monitor.update()
                except Exception as exc:
                    log.warning("Authorization check failed: %s", exc)

            # Initialize session rotator
            session_rotator = SessionRotator(
                cfg=acc_cfg,
                store=session_store,
                ac=ac,
                breaker=breaker,
                rotation_config=rot_config,
                health_monitor=health_monitor,
                reconnector=None,  # Set after reconnector created
            )
            recovery_hook = session_rotator.recover
            # Ensure standby exists at startup and verify health
            standby_ready = await session_rotator.ensure_standby()
            if not standby_ready:
                log.warning("[Account%d] Standby is not ready; recovery capacity is reduced", acc_cfg.index)
            # Initial health.json write
            await health_monitor.update()

            # Step 6: Run reconnector + file watcher concurrently
            # v3.2.7: reconnector receives the connection settings too — its
            # cheap connectivity probes must test the endpoint the chosen
            # mode actually dials (e.g. a CF WebSocket host), otherwise a
            # Telegram-IP probe would misclassify a proxy-mode outage as
            # TELEGRAM_DOWN forever in a network where Telegram IPs are
            # blocked but the CF route works.
            log.debug("Creating AccountReconnector for account %d", acc_cfg.index)
            reconnector = AccountReconnector(ac, loader, self.connection_settings, recovery_hook, health_monitor)
            log.debug("AccountReconnector created for account %d", acc_cfg.index)

            # Link rotator to reconnector for health monitoring
            if session_rotator:
                session_rotator._reconnector = reconnector
            # Probe loop REMOVED v3.2.15 - standby is COLD, probe on-demand only

            log.debug("About to call asyncio.gather for account %d", acc_cfg.index)
            try:
                log.debug("Starting asyncio.gather for account %d", acc_cfg.index)
                await asyncio.gather(
                    reconnector.run(),
                    loader.watch(),
                )
                log.debug("asyncio.gather completed for account %d", acc_cfg.index)
            except asyncio.CancelledError:
                log.info("Shutdown requested.")
            except Exception as exc:
                log.exception("Exception in asyncio.gather for account %d: %s", acc_cfg.index, exc)
                raise
            finally:
                # session_rotator.stop_probe_loop() REMOVED v3.2.15 - no probe loop
                pass

                try:
                    log.info("Shutdown: stopping reconnector and cleaning up clients...")
                    await reconnector.stop()
                except Exception as exc:
                    log.warning("Error stopping reconnector: %s", exc)

                manager = get_connection_manager()
                try:
                    await manager.shutdown_account(acc_cfg.index)
                except Exception as exc:
                    log.warning("ConnectionManager account shutdown failed: %s", exc)

                # Only clients absent from the manager registry use the legacy
                # direct close path (notably brand-new file sessions without an auth key).
                candidates = [ac.client]
                if client is not ac.client:
                    candidates.append(client)
                for candidate in candidates:
                    if candidate is None or not candidate.is_connected():
                        continue
                    fingerprint = compute_auth_key_fingerprint(candidate.session)
                    registration = manager.get_registration(fingerprint) if fingerprint else None
                    if registration is not None:
                        log.warning(
                            "Client remains registered after shutdown attempt (state=%s); retaining manager ownership",
                            registration.state.name,
                        )
                        continue
                    try:
                        await asyncio.wait_for(candidate.disconnect(), timeout=10.0)
                    except Exception as exc:
                        log.warning("Unmanaged client disconnect failed: %s", exc)

                log.info("Disconnected.")
            log.debug("start_account() EXIT for account %d", acc_cfg.index)


__all__ = ["CompositionRoot"]
