#!/usr/bin/env python3
"""
settings.py  (repository root)
════════════════════════════════════════════════════════════════
Thin launcher for the connection-settings CLI
(Userbot.settings_menu.cli).

    python settings.py            interactive menu
    python settings.py <command>  one-shot command (see --help)

`help` is answered here, before any project import, so it is instant and
works even when the dependencies are not installed. Every other command is
handed to the real CLI, which validates its own arguments.
"""
import sys

if sys.version_info < (3, 11):
    sys.exit(
        "TeleWeave needs Python 3.11 or newer "
        f"(this is {sys.version_info[0]}.{sys.version_info[1]}). "
        "Install a newer Python and re-run the installer."
    )

sys.dont_write_bytecode = True  # Prevent __pycache__ folders

# Keep in sync with _USAGE in Userbot/settings_menu/cli.py
USAGE = """Usage: python settings.py [command]

No command   interactive menu (single-keypress)

Commands:
  show                          print the current settings and exit
  set-direct                    switch to direct connection
  set-socks5 [host port [user] [pass]]
                                switch to SOCKS5 (prompts when args omitted)
  set-cf-no-worker              CF via Telegram's official endpoints
  set-cf-worker [domain]        CF via your relay Worker (prompts when
                                the domain is omitted)
  test                          live test of the active route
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
    try:
        from Userbot.settings_menu.cli import main
    except KeyboardInterrupt:
        return 130
    except ImportError as exc:
        return _import_error_hint(exc)
    main()  # exits with its own status code
    return 0


if __name__ == "__main__":
    sys.exit(_run())
