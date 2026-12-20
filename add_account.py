#!/usr/bin/env python3
"""
add_account.py  (repository root)
════════════════════════════════════════════════════════════════
Thin launcher for the Account Manager
(Userbot.account_management.cli).

    python add_account.py         interactive account manager
    python add_account.py help    show help

`help` is answered here, before any project import, so it is instant and
works even when the dependencies are not installed. The Account Manager
takes no other arguments; anything else is rejected with exit code 2.
"""
import sys

if sys.version_info < (3, 11):
    sys.exit(
        "TeleWeave needs Python 3.11 or newer "
        f"(this is {sys.version_info[0]}.{sys.version_info[1]}). "
        "Install a newer Python and re-run the installer."
    )

sys.dont_write_bytecode = True  # Prevent __pycache__ folders

# Keep in sync with the menu printed by Userbot/account_management/cli.py
USAGE = """Usage: python add_account.py [help]

No args      interactive account manager (type the option number, then Enter)

Commands:
  help          show this help and exit

Menu options:
  1  Add new account (full login or StringSession import)
  2  Re-login / replace Active session
  3  Edit account details and 2FA configuration
  4  Remove account (move local files to trash)
  5  List accounts
  6  Verify Active and Standby sessions
  7  Exit
"""


def _import_error_hint(exc: BaseException) -> int:
    import os

    if os.environ.get("TELEWEAVE_DEBUG"):
        raise exc
    fix = "run.bat reinstall" if sys.platform == "win32" else "teleweave update --reinstall-deps"
    print(f"\nCould not load TeleWeave: {type(exc).__name__}: {exc}", file=sys.stderr)
    print(f"  Python in use : {sys.executable}", file=sys.stderr)
    print(f"  Likely fix    : {fix}", file=sys.stderr)
    print("  (set TELEWEAVE_DEBUG=1 to see the full traceback)", file=sys.stderr)
    return 1


def _run() -> int:
    args = sys.argv[1:]
    if args and args[0] in ("help", "--help", "-h"):
        print(USAGE)
        return 0
    if args:
        print(f"Unknown argument: {args[0]}\n", file=sys.stderr)
        print(USAGE, file=sys.stderr)
        return 2
    try:
        from Userbot.account_management.cli import main
    except KeyboardInterrupt:
        return 130
    except ImportError as exc:
        return _import_error_hint(exc)
    main()  # may exit with its own status code (e.g. 2 when the bot owns the lock)
    return 0


if __name__ == "__main__":
    sys.exit(_run())
