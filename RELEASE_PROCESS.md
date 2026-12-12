# Release Process — TeleWeave (Direct-to-Main)

**Reference:** Use this for every future v3.2.x release from ZIP backups.

---

## 1. Extract ZIP to Temp

```bash
# From D:\Desktop\project\userbot_own\backups\
unzip -o v3.2.15.zip -d /tmp/zip_extract/
```

---

## 2. Compare Local vs ZIP (Critical)

```bash
cd D:/Desktop/projects/TeleWeave
diff -r /tmp/zip_extract/TeleWeave/ . --exclude=.git --exclude=__pycache__ --exclude=.env
```

**Must be zero differences** before committing. If differences exist:
- **Local fixes superior to ZIP?** Keep local (e.g., single `OSError` in handlers.py)
- **ZIP has new files?** Copy them (e.g., install.sh, update.sh from newer ~/TeleWeave/)
- **ZIP has bug?** Don't apply (e.g., duplicate `OSError, OSError`)

---

## 3. Sync Local to ZIP (Exact Match)

```bash
# After resolving differences, make local match ZIP exactly
cp -r /tmp/zip_extract/TeleWeave/* D:/Desktop/projects/TeleWeave/
# Re-apply any verified local fixes
```

---

## 4. Verify Version Files (All 4 must match)

```bash
cat VERSION
grep version pyproject.toml | head -1
grep __version__ Userbot/__init__.py
grep -i "current version" README.md
# All must show: 3.2.15
```

---

## 5. Verify Critical Files

```bash
# auto_forwarder handlers - must have SINGLE OSError
grep -n "OSError" Userbot/modules/packages/auto_forwarder/handlers.py
# Should show 3 lines, each: except (OSError, asyncio.TimeoutError)

# install.sh & update.sh must exist
ls -la install.sh update.sh
```

---

## 6. Commit & Push (Direct-to-Main)

```bash
cd D:/Desktop/projects/TeleWeave
git add -A
git commit -m "3.2.15" --author="parham <parham@example.com>"
git push origin main
```

---

## 7. Tag & Push (Force by Name)

```bash
git tag -f v3.2.15
git push origin v3.2.15 --force
```

---

## 8. Verify Remote

```bash
git ls-remote --tags origin v3.2.15
git ls-remote --heads origin
# Only main branch should exist
```

---

## 9. Cleanup Temp

```bash
rm -rf /tmp/zip_extract/
```

---

## Common Pitfalls (From This Release)

| Issue | Fix |
|-------|-----|
| ZIP has `OSError, OSError` duplicate | Keep local single `OSError` |
| install.sh/update.sh missing | Copy from `~/TeleWeave/` before commit |
| Stale branch on GitHub | `git push origin --delete fix/...` |
| GH_TOKEN stale | Restart Claude app; git uses token in remote URL |
| Author shows "Test" | Always use `--author="parham <parham@example.com>"` |

---

## Key Files to Check Each Release

- `Userbot/config/models.py` — TERMINAL_LOG_LEVEL field
- `Userbot/config/loader.py` — legacy migration order, terminal_log_level
- `Userbot/core/session_rotator.py` — `_probe` signature, no duplicate finally
- `Userbot/modules/packages/auto_forwarder/handlers.py` — single OSError
- `.env.example` — TERMINAL_LOG_LEVEL comment
- `install.sh` / `update.sh` — from ~/TeleWeave/ (newer than ZIP sometimes)

---

**Remember:** One commit, one tag, direct-to-main. No branches, no PRs.