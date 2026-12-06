"""
Userbot/core/notifier.py
════════════════════════════════════════════════════════════════
Notifier — Real-time alerts for session rotation events.

Sends notifications via a dedicated Telegram bot (not the userbot itself)
to avoid circular dependency when the userbot is down.

Configuration via environment variables:
  NOTIFIER_BOT_TOKEN    — Bot token from @BotFather
  NOTIFIER_CHAT_ID      — Target chat ID (user or group) for alerts
  NOTIFIER_ENABLED      — "true" to enable (default: false)

If not configured or disabled, falls back to logging only.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import asyncio
import os
from typing import Optional

from Userbot.core.logging_setup import get_logger

log = get_logger(__name__)


class Notifier:
    """
    Sends rotation alerts via a separate notification bot.

    The notification bot is independent of the userbot accounts — it's a
    simple bot that only sends messages. This avoids the circular problem
    where the userbot is down and can't send its own alerts.

    If not configured, all alerts are logged at INFO level instead.
    """

    def __init__(self) -> None:
        self._bot_token = os.environ.get("NOTIFIER_BOT_TOKEN", "").strip()
        # NOTIFIER_CHAT_ID is now optional — per-account user_id from account.json is preferred
        self._chat_id = os.environ.get("NOTIFIER_CHAT_ID", "").strip()
        self._enabled = (
            os.environ.get("NOTIFIER_ENABLED", "false").strip().lower() == "true"
            and bool(self._bot_token)
        )

        if self._enabled:
            log.info("Notifier: enabled (bot token configured)")
        else:
            log.info("Notifier: disabled (set NOTIFIER_ENABLED=true, NOTIFIER_BOT_TOKEN to enable)")

    async def alert(self, account_index: int, message: str, chat_id: int | None = None) -> None:
        """
        Send an alert for the given account.

        If notifier is disabled or send fails, logs the message instead.

        Args:
            account_index: Account number for prefix
            message: Alert message
            chat_id: Optional per-account chat_id. If not provided, uses global NOTIFIER_CHAT_ID.
        """
        formatted = f"[Account{account_index}] {message}"
        target_chat_id = chat_id or self._chat_id

        if not self._enabled:
            log.info("NOTIFIER (disabled): %s", formatted)
            return

        if not target_chat_id:
            log.warning("Notifier: no chat_id available (global or per-account) — logging only")
            log.info("NOTIFIER (fallback): %s", formatted)
            return

        # Send via Telegram Bot API
        try:
            import aiohttp
        except ImportError:
            log.warning("Notifier: aiohttp not installed — cannot send Telegram alerts")
            log.info("NOTIFIER (fallback): %s", formatted)
            return

        url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
        payload = {
            "chat_id": target_chat_id,
            "text": formatted,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, timeout=10) as resp:
                    if resp.status == 200:
                        log.debug("Notifier: alert sent for account %d to chat_id %s", account_index, target_chat_id)
                    else:
                        text = await resp.text()
                        log.warning("Notifier: send failed (%d): %s", resp.status, text)
                        log.info("NOTIFIER (fallback): %s", formatted)
        except asyncio.TimeoutError:
            log.warning("Notifier: timeout sending alert")
            log.info("NOTIFIER (fallback): %s", formatted)
        except Exception as exc:
            log.warning("Notifier: error sending alert: %s", exc)
            log.info("NOTIFIER (fallback): %s", formatted)

    @property
    def is_enabled(self) -> bool:
        return self._enabled


__all__ = ["Notifier"]