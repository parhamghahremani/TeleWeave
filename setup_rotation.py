#!/usr/bin/env python3
"""
Automated setup script for account 905 rotation.
Runs: enable rotation -> set 2FA passphrase -> create standby now
"""
import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, "D:/Desktop/project/userbot_own")

from Userbot.account_management.cli import _write_cfg, _read_cfg
from Userbot.core.session_store import SessionStore, SessionsDoc, SessionSlot, BreakerState
from Userbot.core.two_fa_vault import TwoFaVault

ACCOUNTS_DIR = Path("D:/Desktop/project/userbot_own/Userbot/accounts")
BASE_DIR = Path("D:/Desktop/project/userbot_own/Userbot")

async def setup_account_1():
    """Setup rotation for account 1 (905)"""
    account_dir = ACCOUNTS_DIR / "1"
    cfg = _read_cfg(account_dir)

    print("=" * 60)
    print(f"Setting up rotation for Account #1 ({cfg.get('label', '905')})")
    print(f"Phone: {cfg.get('phone')}")
    print("=" * 60)

    # 1. Enable rotation with defaults
    print("\n[1/4] Enabling rotation...")
    cfg["rotation"] = {
        "enabled": True,
        "max_creations_per_24h": 2,
        "probe_interval_s": 21600,  # 6 hours
        "code_timeout_s": 90.0,
    }
    if _write_cfg(account_dir, cfg):
        print("  ✓ Rotation enabled")
    else:
        print("  ✗ Failed to enable rotation")
        return

    # 2. Create initial sessions.json with active session from account.json
    print("\n[2/4] Creating sessions.json with active session...")
    store = SessionStore(account_dir, 1)

    session_string = str(cfg.get("session_string", "")).strip()
    if not session_string:
        print("  ✗ No session_string in account.json")
        return

    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    active_slot = SessionSlot(
        slot="A",
        string=session_string,
        created_at=now_iso,
        status="healthy",
        last_probe_ok=now_iso,
    )

    # Create sessions.json with active session
    doc = SessionsDoc(
        schema=1,
        active=active_slot,
        standby=None,
        rotation_count=0,
        last_rotation=None,
        breaker=BreakerState(),
        two_fa=None,
        bot_config=None,
    )

    await store._atomic_write(doc)
    print("  ✓ sessions.json created with active session")

    # 3. Set 2FA passphrase
    print("\n[3/4] Setting 2FA passphrase...")
    vault = TwoFaVault(account_index=1)
    passphrase = "test_passphrase_905"

    try:
        encrypted = await vault.set_password(passphrase, "test_verification_string")
        if encrypted:
            await store.save_two_fa(encrypted)
            print("  ✓ 2FA vault initialized")
        else:
            print("  ✗ Failed to initialize vault")
    except Exception as exc:
        print(f"  ✗ Failed: {exc}")

    # 4. Create standby now
    print("\n[4/4] Creating standby session...")
    try:
        from telethon import TelegramClient
        from telethon.network.connection import ConnectionTcpAbridged
        from telethon.sessions import StringSession
        from telethon import errors as tl_errors
        from Userbot.config.loader import load_connection_settings
        from Userbot.config.models import Paths
        from Userbot.core.connection_selector import connection_mode_kwargs

        session = StringSession(session_string)
        conn = load_connection_settings(Paths.from_base(BASE_DIR))
        kwargs = {"connection": ConnectionTcpAbridged}
        kwargs.update(connection_mode_kwargs(conn, default_connection=ConnectionTcpAbridged))

        client = TelegramClient(session, cfg["api_id"], cfg["api_hash"], **kwargs)

        await asyncio.wait_for(client.connect(), timeout=30.0)
        authorized = await asyncio.wait_for(client.is_user_authorized(), timeout=10.0)

        if not authorized:
            print("  ✗ Current session not authorized")
            return

        me = await asyncio.wait_for(client.get_me(), timeout=10.0)
        print(f"  ✓ Current session: {me.first_name} (ID: {me.id})")

        # Clone the auth key
        new_session_string = StringSession.save(client.session)
        await client.disconnect()

        # Verify the new session
        test_client = TelegramClient(StringSession(new_session_string), cfg["api_id"], cfg["api_hash"], **kwargs)
        await asyncio.wait_for(test_client.connect(), timeout=10.0)
        authorized = await asyncio.wait_for(test_client.is_user_authorized(), timeout=5.0)

        if not authorized:
            print("  ✗ Cloned session failed authorization")
            return

        test_me = await asyncio.wait_for(test_client.get_me(), timeout=5.0)
        if test_me.id != me.id:
            print("  ✗ Cloned session belongs to different user!")
            return

        await test_client.disconnect()

        # Save as standby
        await store.set_standby(new_session_string)
        await store.mark("standby", "healthy")

        print("  ✓ Standby session created and verified!")
        print("  ✓ Standby saved to sessions.json")

    except tl_errors.AuthKeyError as exc:
        print(f"  ✗ Auth key error: {exc}")
    except TimeoutError:
        print("  ✗ Connection timed out")
    except Exception as exc:
        print(f"  ✗ Failed: {exc}")

    print("\n" + "=" * 60)
    print("Setup complete for account 905!")
    print("=" * 60)

    # Show final status
    doc = await store.load()
    if doc:
        print(f"\nActive: {'Yes' if doc.active else 'No'}")
        if doc.active:
            print(f"  Status: {doc.active.status}")
            print(f"  Created: {doc.active.created_at}")
        print(f"Standby: {'Yes' if doc.standby else 'No'}")
        if doc.standby:
            print(f"  Status: {doc.standby.status}")
            print(f"  Created: {doc.standby.created_at}")

if __name__ == "__main__":
    asyncio.run(setup_account_1())