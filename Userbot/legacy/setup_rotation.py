#!/usr/bin/env python3
"""
LEGACY — DO NOT USE
════════════════════════════════════════════════════════════════════════════════
This script is ARCHIVED and no longer supported.

It was a machine-specific, hard-coded setup for a single account (account 905)
that bypassed the standard SessionStore APIs and created a duplicate
authorization key instead of using the proper SessionRotator lifecycle.

REPLACEMENT:
- Session rotation is now handled automatically by SessionRotator during
  the main application's startup lifecycle.
- The CLI defers standby creation to the main application.
- Use the main Userbot startup to initialize rotation:
    python -m Userbot

If you need to manually configure rotation settings, edit the account's
account.json "rotation" field directly, then start the main application.

This script is kept for historical reference only.
"""
import sys

def main():
    print("=" * 70)
    print("LEGACY SCRIPT — setup_rotation.py")
    print("=" * 70)
    print()
    print("This script is ARCHIVED and no longer supported.")
    print()
    print("Session rotation is now handled automatically by SessionRotator during")
    print("the main application's startup lifecycle.")
    print()
    print("To set up rotation for an account:")
    print("  1. Ensure account.json has a valid Active session in sessions.json")
    print("  2. Configure rotation settings in account.json (optional):")
    print('     "rotation": {')
    print('       "enabled": true,')
    print('       "max_creations_per_24h": 2,')
    print('       "probe_interval_s": 21600,')
    print('       "code_timeout_s": 90.0')
    print('     }')
    print("  3. Start the main Userbot:")
    print("     python -m Userbot")
    print()
    print("The main application's SessionRotator will:")
    print("  - Verify the Active session")
    print("  - Create a Standby session if 2FA password is configured")
    print("  - Manage rotation lifecycle automatically")
    print()
    print("For account management (add, re-login, verify, remove), use:")
    print("     python -m Userbot.account_management.cli")
    print()
    sys.exit(1)

if __name__ == "__main__":
    main()