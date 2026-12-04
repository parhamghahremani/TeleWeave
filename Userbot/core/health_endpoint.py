"""
Userbot/core/health_endpoint.py
════════════════════════════════════════════════════════════════
Optional HTTP /health endpoint for session rotation monitoring.

Run as a background task alongside the bot. Exposes:
  GET /health                    — Overall health (all accounts)
  GET /health/account/{index}    — Single account health.json
  GET /health/ready              — Readiness probe (for k8s)
  GET /health/live               — Liveness probe (for k8s)

Enable via environment variable: HEALTH_ENDPOINT_ENABLED=true
Configure port: HEALTH_ENDPOINT_PORT=8080 (default)
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Optional

from Userbot.core.logging_setup import get_logger

log = get_logger(__name__)

# Check for aiohttp availability
try:
    from aiohttp import web
    _AIOHTTP_AVAILABLE = True
except ImportError:
    _AIOHTTP_AVAILABLE = False
    web = None


class HealthEndpoint:
    """
    Optional HTTP health endpoint for external monitoring.

    Runs on a separate port (default 8080) to avoid interfering with
    the bot's operation. Reads health.json files directly from disk.
    """

    def __init__(self, base_dir: Path, port: int = 8080) -> None:
        self._base_dir = base_dir
        self._port = port
        self._app: Optional[web.Application] = None
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None

    async def start(self) -> None:
        """Start the HTTP server."""
        if not _AIOHTTP_AVAILABLE:
            log.warning("HealthEndpoint: aiohttp not installed — endpoint disabled")
            return

        self._app = web.Application()
        self._app.router.add_get("/health", self._handle_overall_health)
        self._app.router.add_get("/health/account/{index}", self._handle_account_health)
        self._app.router.add_get("/health/ready", self._handle_ready)
        self._app.router.add_get("/health/live", self._handle_live)

        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "0.0.0.0", self._port)
        await self._site.start()

        log.info("HealthEndpoint: started on http://0.0.0.0:%d", self._port)

    async def stop(self) -> None:
        """Stop the HTTP server."""
        if self._site:
            await self._site.stop()
        if self._runner:
            await self._runner.cleanup()
        log.info("HealthEndpoint: stopped")

    # ── Handlers ──────────────────────────────────────────────────────────────

    async def _handle_overall_health(self, request: web.Request) -> web.Response:
        """GET /health — aggregate health of all accounts."""
        accounts_dir = self._base_dir / "accounts"
        if not accounts_dir.exists():
            return web.json_response({"status": "no_accounts", "accounts": {}})

        overall = {"status": "healthy", "accounts": {}}
        has_unhealthy = False

        for acc_dir in sorted(accounts_dir.iterdir(), key=lambda p: int(p.name) if p.name.isdigit() else 999):
            if not acc_dir.is_dir() or not acc_dir.name.isdigit():
                continue

            health_file = acc_dir / "health.json"
            if health_file.exists():
                try:
                    data = json.loads(health_file.read_text(encoding="utf-8"))
                    overall["accounts"][acc_dir.name] = data
                    if data.get("active", {}).get("status") != "healthy":
                        has_unhealthy = True
                    if data.get("standby", {}).get("status") == "missing":
                        has_unhealthy = True
                except (json.JSONDecodeError, OSError):
                    overall["accounts"][acc_dir.name] = {"status": "error", "error": "cannot_read_health_json"}
                    has_unhealthy = True
            else:
                overall["accounts"][acc_dir.name] = {"status": "no_health_file"}
                has_unhealthy = True

        if has_unhealthy:
            overall["status"] = "degraded"

        return web.json_response(overall)

    async def _handle_account_health(self, request: web.Request) -> web.Response:
        """GET /health/account/{index} — single account health.json."""
        index = request.match_info["index"]
        health_file = self._base_dir / "accounts" / index / "health.json"

        if not health_file.exists():
            return web.json_response({"error": "not_found"}, status=404)

        try:
            data = json.loads(health_file.read_text(encoding="utf-8"))
            return web.json_response(data)
        except (json.JSONDecodeError, OSError) as exc:
            return web.json_response({"error": "cannot_read", "detail": str(exc)}, status=500)

    async def _handle_ready(self, request: web.Request) -> web.Response:
        """GET /health/ready — Kubernetes readiness probe."""
        # Ready if at least one account has healthy active session
        accounts_dir = self._base_dir / "accounts"
        if not accounts_dir.exists():
            return web.json_response({"ready": False, "reason": "no_accounts"}, status=503)

        for acc_dir in accounts_dir.iterdir():
            if not acc_dir.is_dir() or not acc_dir.name.isdigit():
                continue
            health_file = acc_dir / "health.json"
            if health_file.exists():
                try:
                    data = json.loads(health_file.read_text(encoding="utf-8"))
                    if data.get("active", {}).get("status") == "healthy":
                        return web.json_response({"ready": True})
                except (json.JSONDecodeError, OSError):
                    continue

        return web.json_response({"ready": False, "reason": "no_healthy_active_session"}, status=503)

    async def _handle_live(self, request: web.Request) -> web.Response:
        """GET /health/live — Kubernetes liveness probe."""
        # Always live if the HTTP server is responding
        return web.json_response({"alive": True})


def create_health_endpoint(base_dir: Path, port: int = 8080) -> Optional[HealthEndpoint]:
    """Factory: returns HealthEndpoint if enabled, else None."""
    enabled = os.environ.get("HEALTH_ENDPOINT_ENABLED", "false").strip().lower() == "true"
    if not enabled:
        return None
    if not _AIOHTTP_AVAILABLE:
        log.warning("HealthEndpoint: HEALTH_ENDPOINT_ENABLED=true but aiohttp not installed")
        return None

    port_str = os.environ.get("HEALTH_ENDPOINT_PORT", str(port)).strip()
    try:
        port = int(port_str)
    except ValueError:
        port = 8080

    return HealthEndpoint(base_dir, port)


__all__ = ["HealthEndpoint", "create_health_endpoint"]