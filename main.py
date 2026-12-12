#!/usr/bin/env python3
"""
main.py  (repository root)
════════════════════════════════════════════════════════════════
Thin launcher — delegates to Userbot.app.application.main().

Run:
    python main.py

(No more `cd Userbot/` first — that was only ever needed because the
original main.py relied on Python's script-directory sys.path
auto-insertion to make bare imports like `import config` resolve.
This version uses proper package-relative imports throughout, so it
runs the same from the repository root regardless of your working
directory.)
════════════════════════════════════════════════════════════════
"""
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # Prevent __pycache__ folders

# Load .env FIRST — before any module that reads os.environ directly
# (telegram_client.py, reconnector.py evaluate constants at import time)
from Userbot.config.env import load_dotenv
load_dotenv(Path(__file__).parent / ".env")

from Userbot.app.application import main  # noqa: E402 — must follow dont_write_bytecode above

if __name__ == "__main__":
    # Handle help at launcher level for consistency
    if len(sys.argv) > 1 and sys.argv[1] in ("help", "--help", "-h"):
        print("Usage: python main.py [help]\n")
        print("No args      start the userbot")
        print()
        print("Commands:")
        print("  help          show this help and exit")
        sys.exit(0)
    main()
