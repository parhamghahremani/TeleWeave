#!/usr/bin/env bash
#
# update.sh — safe, fast updater for TeleWeave/Userbot (Termux / Linux).
#
#   teleweave update                 update code + dependencies
#   teleweave update --check         show what an update would bring (changes nothing)
#   teleweave update --force         stash local edits / park local-only commits, then update
#   teleweave update --rollback      go back to the version before the last update
#   bash ~/TeleWeave/update.sh [options]        (same thing, without the launcher)
#
# Options:
#   --check            Fetch and report only. Nothing is modified.
#   --force            Do not ask before stashing local changes or parking local
#                      commits. Nothing is destroyed: changes go to `git stash`,
#                      commits go to a `teleweave-backup-<time>` branch.
#   -y, --yes          Answer "yes" to confirmation prompts.
#   --upgrade-deps     pip install --upgrade (otherwise pip runs only when
#                      requirements.txt changed).
#   --reinstall-deps   Force the dependency step even if requirements.txt is unchanged.
#   --recreate-venv    Delete and rebuild .venv from scratch.
#   --no-backup        Skip the user-data backup taken before an update.
#   --backup-only      Only back up accounts/, data/, .env and exit.
#   --rollback         Restore the commit that was active before the last update.
#   -h, --help         Show this help.
#
# Guarantees:
#   * Never runs `git reset --hard`. Updates are fast-forward only; the single
#     "move the branch" operation uses `git reset --keep`, which refuses to
#     overwrite uncommitted work.
#   * Refuses to run if user data (accounts/, data/, .env) is tracked by Git,
#     not git-ignored, or would be tracked by the incoming commits.
#   * Backs up user data before changing code; keeps the newest 5 backups.
#   * If anything fails after the code was updated, the previous commit is
#     restored automatically.
#   * Dependencies are installed only when requirements.txt (or Python) changed.
#
# Environment: TELEWEAVE_STATE (default ~/.teleweave), UPDATE_FORCE=1 (same as --force).

set -Eeuo pipefail
export GIT_TERMINAL_PROMPT=0

# ─────────────────────────────── configuration ───────────────────────────────
SCRIPT_PATH="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/$(basename -- "${BASH_SOURCE[0]}")"
INSTALL_DIR="$(dirname -- "$SCRIPT_PATH")"
STATE_DIR="${TELEWEAVE_STATE:-${HOME}/.teleweave}"
BACKUP_DIR="${STATE_DIR}/backups"
LOCK_DIR="${STATE_DIR}/update.lock"
KEEP_BACKUPS=5
OFFICIAL_REPO_URL="https://github.com/parhamghahremani/TeleWeave.git"

# Runtime data lives in Userbot/accounts and Userbot/data; .env is read from
# the repository root. The other spellings are kept for older layouts.
PROTECTED_PATHS=(.env accounts data Userbot/accounts Userbot/data Userbot/.env)

VENV_DIR="${INSTALL_DIR}/.venv"
if [[ -x "${VENV_DIR}/Scripts/python.exe" && ! -e "${VENV_DIR}/bin/python" ]]; then
  VENV_PY="${VENV_DIR}/Scripts/python.exe"   # Git-Bash on Windows
else
  VENV_PY="${VENV_DIR}/bin/python"
fi

# ───────────────────────────────── output ────────────────────────────────────
if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  R=$'\033[0m'; B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; E=$'\033[31m'; C=$'\033[36m'
else
  R=""; B=""; G=""; Y=""; E=""; C=""
fi
log()  { printf '%b[update]%b %s\n' "$C" "$R" "$*"; }
ok()   { printf '%b[  OK  ]%b %s\n' "$G" "$R" "$*"; }
warn() { printf '%b[ WARN ]%b %s\n' "$Y" "$R" "$*" >&2; }
die()  { printf '%b[ FAIL ]%b %s\n' "$E" "$R" "$*" >&2; exit 1; }
indent() { sed 's/^/         /'; }

# ───────────────────────────────── state ─────────────────────────────────────
CHECK_ONLY=0; FORCE="${UPDATE_FORCE:-0}"; ASSUME_YES=0
UPGRADE_DEPS=0; FORCE_DEPS=0; RECREATE_VENV=0; DO_BACKUP=1
BACKUP_ONLY=0; ROLLBACK_CMD=0
ORIG_ARGS=("$@")
LOCK_HELD=""
ROLLBACK_SHA=""       # set once code has been changed; used by the EXIT handler
BRANCH=""; REMOTE_REF=""
OLD_SHA=""; OLD_VERSION=""; NEW_SHA=""; NEW_VERSION=""
VENV_REBUILT=0

usage() { sed -n '3,38p' "$SCRIPT_PATH" | sed 's/^# \{0,1\}//'; }

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --check)          CHECK_ONLY=1 ;;
      --force)          FORCE=1 ;;
      -y|--yes)         ASSUME_YES=1 ;;
      --upgrade-deps)   UPGRADE_DEPS=1 ;;
      --reinstall-deps) FORCE_DEPS=1 ;;
      --recreate-venv)  RECREATE_VENV=1 ;;
      --no-backup)      DO_BACKUP=0 ;;
      --backup-only)    BACKUP_ONLY=1 ;;
      --rollback)       ROLLBACK_CMD=1 ;;
      -h|--help|help)   usage; exit 0 ;;
      *) printf 'Unknown option: %s\n\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
    shift
  done
}

# ──────────────────────────── cleanup & rollback ─────────────────────────────
rollback_code() {
  [[ -n "$ROLLBACK_SHA" ]] || return 0
  local sha="$ROLLBACK_SHA"; ROLLBACK_SHA=""
  warn "Update failed — restoring the previous version (${sha:0:7})..."
  if git -C "$INSTALL_DIR" reset --keep "$sha" >/dev/null 2>&1; then
    ok "Previous version restored. Your data was not touched."
  else
    warn "Automatic rollback failed. Restore manually with:"
    warn "  git -C '${INSTALL_DIR}' reset --keep ${sha}"
  fi
}

on_exit() {
  local rc=$?
  trap - EXIT ERR
  if [[ $rc -ne 0 ]]; then rollback_code; fi
  if [[ -n "$LOCK_HELD" ]]; then rm -rf "$LOCK_HELD"; fi
  exit "$rc"
}
on_error() {
  local rc=$? line="${BASH_LINENO[0]:-?}"
  printf '%b[ FAIL ]%b update.sh stopped at line %s (exit %s).\n' "$E" "$R" "$line" "$rc" >&2
}
trap on_error ERR
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

acquire_lock() {
  mkdir -p "$STATE_DIR"; chmod 700 "$STATE_DIR" 2>/dev/null || true
  local pid=""
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    printf '%s\n' "$$" >"$LOCK_DIR/pid"; LOCK_HELD="$LOCK_DIR"; return 0
  fi
  pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
  if [[ "$pid" == "$$" ]]; then LOCK_HELD="$LOCK_DIR"; return 0; fi   # re-exec of ourselves
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    die "Another TeleWeave update/install is running (PID ${pid})."
  fi
  warn "Removing a stale lock (PID ${pid:-unknown} is no longer running)."
  rm -rf "$LOCK_DIR"
  mkdir "$LOCK_DIR" 2>/dev/null || die "Could not create lock ${LOCK_DIR}."
  printf '%s\n' "$$" >"$LOCK_DIR/pid"; LOCK_HELD="$LOCK_DIR"
}

# ───────────────────────────────── helpers ───────────────────────────────────
git_() { git -C "$INSTALL_DIR" "$@"; }
path_exists() { [[ -e "$1" || -L "$1" ]]; }
is_termux() { [[ -n "${TERMUX_VERSION:-}" || "${PREFIX:-}" == *com.termux* ]]; }

read_version() {
  local v="unknown"
  if [[ -f "${INSTALL_DIR}/VERSION" ]]; then IFS= read -r v <"${INSTALL_DIR}/VERSION" || true; fi
  printf '%s\n' "${v:-unknown}"
}

# Ask a yes/no question. Works under `curl | bash` by reading /dev/tty.
confirm() {
  local msg="$1" ans=""
  [[ "$ASSUME_YES" == "1" || "$FORCE" == "1" ]] && return 0
  if [[ -t 0 ]]; then
    printf '%b[ ASK  ]%b %s [y/N]: ' "$Y" "$R" "$msg" >&2
    read -r ans || ans=""
  elif ( : </dev/tty ) 2>/dev/null; then
    printf '%b[ ASK  ]%b %s [y/N]: ' "$Y" "$R" "$msg" >/dev/tty
    read -r ans </dev/tty || ans=""
  else
    return 1
  fi
  [[ "$ans" =~ ^[Yy]$ ]]
}

find_system_python() {
  local c
  for c in python3 python; do
    if command -v "$c" >/dev/null 2>&1 \
       && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      printf '%s\n' "$c"; return 0
    fi
  done
  return 1
}

# PIDs of bot processes (main.py) whose working directory is this installation.
bot_pids() {
  local pid cwd pf="${STATE_DIR}/bot.pid"
  if [[ -r "$pf" ]]; then
    pid="$(cat "$pf" 2>/dev/null || true)"
    [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null && printf '%s\n' "$pid"
  fi
  command -v pgrep >/dev/null 2>&1 || return 0
  for pid in $(pgrep -f 'main\.py' 2>/dev/null || true); do
    [[ "$pid" == "$$" ]] && continue
    cwd="$(readlink "/proc/${pid}/cwd" 2>/dev/null || true)"
    [[ "$cwd" == "$INSTALL_DIR" ]] && printf '%s\n' "$pid"
  done
  return 0
}

# ───────────────────────── protected user-data checks ────────────────────────
EXISTING_PROTECTED=()

assert_protected_paths_safe() {
  local rel tracked unignored
  tracked="$(git_ ls-files -- "${PROTECTED_PATHS[@]}" 2>/dev/null || true)"
  if [[ -n "$tracked" ]]; then
    printf '%s\n' "$tracked" | indent >&2
    die "User-data paths above are tracked by Git. Refusing to update (run: git rm -r --cached <path>)."
  fi
  EXISTING_PROTECTED=()
  for rel in "${PROTECTED_PATHS[@]}"; do
    if path_exists "${INSTALL_DIR}/${rel}"; then EXISTING_PROTECTED+=("$rel"); fi
  done
  if ((${#EXISTING_PROTECTED[@]})); then
    unignored="$(git_ status --porcelain --untracked-files=all -- "${EXISTING_PROTECTED[@]}" 2>/dev/null || true)"
    if [[ -n "$unignored" ]]; then
      printf '%s\n' "$unignored" | indent >&2
      die "User data above is not covered by .gitignore. Add matching rules; nothing was changed."
    fi
  fi
}

assert_remote_clean() {
  local ref="$1" bad
  bad="$(git_ ls-tree -r --name-only "$ref" -- "${PROTECTED_PATHS[@]}" 2>/dev/null || true)"
  if [[ -n "$bad" ]]; then
    printf '%s\n' "$bad" | indent >&2
    die "The remote branch tracks files inside protected user-data paths. Refusing to merge."
  fi
}

verify_protected_preserved() {
  local rel
  for rel in "${EXISTING_PROTECTED[@]}"; do
    path_exists "${INSTALL_DIR}/${rel}" || die "User data disappeared during update: ${rel}"
  done
  assert_protected_paths_safe
}

# ──────────────────────────────── backup ─────────────────────────────────────
backup_user_data() {
  local rel ts out
  local -a files=() old=()
  for rel in "${PROTECTED_PATHS[@]}"; do
    path_exists "${INSTALL_DIR}/${rel}" && files+=("$rel")
  done
  if ((${#files[@]} == 0)); then log "No user data to back up yet."; return 0; fi
  mkdir -p "$BACKUP_DIR"; chmod 700 "$STATE_DIR" "$BACKUP_DIR" 2>/dev/null || true
  ts="$(date +%Y%m%d-%H%M%S)"
  out="${BACKUP_DIR}/teleweave-data-${ts}.tar.gz"
  if ( umask 077; tar -C "$INSTALL_DIR" -czf "${out}.tmp" -- "${files[@]}" ) 2>/dev/null; then
    mv -f "${out}.tmp" "$out"
    ok "Data backup: ${out}"
  else
    rm -f "${out}.tmp"
    die "Could not back up user data. Fix the problem, or re-run with --no-backup."
  fi
  mapfile -t old < <(ls -1t "${BACKUP_DIR}"/teleweave-data-*.tar.gz 2>/dev/null | tail -n +$((KEEP_BACKUPS + 1)))
  for rel in "${old[@]}"; do rm -f -- "$rel"; done
}

# ───────────────────────────── phase 1: sync code ────────────────────────────
phase_sync() {
  local dirty origin counts ahead behind ts handoff pids

  [[ -d "${INSTALL_DIR}/.git" ]] || die "No Git repository at ${INSTALL_DIR}. Run install.sh first."
  command -v git >/dev/null 2>&1 || die "git is not installed."

  # Repoint the retired repository name (only the author's own old URL).
  origin="$(git_ config --get remote.origin.url 2>/dev/null || true)"
  [[ -n "$origin" ]] || die "Remote 'origin' is not configured."
  if [[ "$origin" == *parhamghahremani/userbot_own* ]]; then
    log "Legacy origin detected (${origin}); switching to ${OFFICIAL_REPO_URL}"
    git_ remote set-url origin "$OFFICIAL_REPO_URL" || die "Could not update origin URL."
  fi

  BRANCH="$(git_ symbolic-ref --quiet --short HEAD 2>/dev/null || true)"
  [[ -n "$BRANCH" ]] || die "Repository is in detached-HEAD state. Check out your deployment branch first."
  REMOTE_REF="refs/remotes/origin/${BRANCH}"
  OLD_SHA="$(git_ rev-parse HEAD)"
  OLD_VERSION="$(read_version)"

  pids="$(bot_pids || true)"
  if [[ -n "$pids" ]]; then
    warn "The bot is currently running. Restart it after the update to use the new code."
  fi

  # 1. Tracked local modifications
  dirty="$(git_ status --porcelain --untracked-files=no 2>/dev/null || true)"
  if [[ -n "$dirty" ]]; then
    warn "Tracked local modifications found:"
    printf '%s\n' "$dirty" | indent >&2
    if [[ "$CHECK_ONLY" == "1" ]]; then
      warn "An update would ask to stash these first."
    elif confirm "Stash them (recoverable with 'git stash list')?"; then
      ts="$(date +%Y%m%d-%H%M%S)"
      git_ -c user.name=teleweave -c user.email=teleweave@localhost \
        stash push --quiet -m "teleweave-pre-update-${ts}" || die "git stash failed."
      ok "Local changes stashed as 'teleweave-pre-update-${ts}'."
    else
      die "Update aborted. Commit or stash your changes, or run: teleweave update --force"
    fi
  fi

  assert_protected_paths_safe

  # 2. Fetch (only the branch we need, no tags)
  log "Fetching origin/${BRANCH}..."
  git_ fetch --quiet --prune --no-tags origin "+refs/heads/${BRANCH}:${REMOTE_REF}" \
    || die "git fetch failed. Check your network and the 'origin' remote."
  git_ show-ref --verify --quiet "$REMOTE_REF" || die "Remote branch origin/${BRANCH} was not found."

  counts="$(git_ rev-list --left-right --count "HEAD...${REMOTE_REF}")"
  ahead="${counts%%[[:space:]]*}"; behind="${counts##*[[:space:]]}"

  if [[ "$CHECK_ONLY" == "1" ]]; then
    if [[ "$behind" == "0" ]]; then ok "Already up to date ($(read_version) @ ${OLD_SHA:0:7})."
    else
      log "${behind} new commit(s) available on origin/${BRANCH}:"
      git_ log --oneline --no-merges -n 15 "HEAD..${REMOTE_REF}" | indent
      git_ show "${REMOTE_REF}:VERSION" 2>/dev/null | sed 's/^/         remote VERSION: /' || true
    fi
    [[ "$ahead" != "0" ]] && warn "You also have ${ahead} local-only commit(s)."
    exit 0
  fi

  # 3. Local-only commits
  if [[ "$ahead" != "0" ]]; then
    warn "Branch '${BRANCH}' has ${ahead} commit(s) that are not on origin/${BRANCH}:"
    git_ log --oneline -n 10 "${REMOTE_REF}..HEAD" | indent >&2
    if confirm "Park them on a backup branch and sync to origin/${BRANCH}?"; then
      ts="$(date +%Y%m%d-%H%M%S)"
      git_ branch "teleweave-backup-${ts}" HEAD || die "Could not create the backup branch."
      ok "Local commits kept on branch 'teleweave-backup-${ts}'."
      assert_remote_clean "$REMOTE_REF"
      [[ "$DO_BACKUP" == "1" ]] && backup_user_data
      ROLLBACK_SHA="$OLD_SHA"
      git_ reset --keep "$REMOTE_REF" >/dev/null || die "Could not move '${BRANCH}' to origin/${BRANCH}."
      behind="0"; ahead="0"
    else
      die "Update aborted. Push your commits (git push origin ${BRANCH}) or use: teleweave update --force"
    fi
  fi

  # 4. Fast-forward
  if [[ "$behind" != "0" ]]; then
    assert_remote_clean "$REMOTE_REF"
    [[ "$DO_BACKUP" == "1" && -z "$ROLLBACK_SHA" ]] && backup_user_data
    log "Applying ${behind} commit(s) (fast-forward only)..."
    ROLLBACK_SHA="$OLD_SHA"
    git_ merge --ff-only --quiet "$REMOTE_REF" \
      || die "Fast-forward failed. Nothing was reset; inspect the error above."
  elif [[ -z "$ROLLBACK_SHA" ]]; then
    ok "Code is already up to date."
  fi

  NEW_SHA="$(git_ rev-parse HEAD)"
  verify_protected_preserved
  if [[ "$NEW_SHA" != "$OLD_SHA" ]]; then
    printf '%s\n' "$OLD_SHA" >"${INSTALL_DIR}/.git/teleweave_prev_sha"
    # Make sure the *new* update.sh is at least parseable before handing over to it.
    bash -n "$SCRIPT_PATH" 2>/dev/null || die "The new update.sh has a syntax error."
  fi
  handoff="$ROLLBACK_SHA"; ROLLBACK_SHA=""   # the next phase takes over rollback duty
  exec env TELEWEAVE_PHASE=post TELEWEAVE_OLD_SHA="$OLD_SHA" TELEWEAVE_ROLLBACK="$handoff" \
       TELEWEAVE_OLD_VERSION="$OLD_VERSION" bash "$SCRIPT_PATH" "${ORIG_ARGS[@]}"
}

phase_rollback_cmd() {
  local prev cur
  [[ -d "${INSTALL_DIR}/.git" ]] || die "No Git repository at ${INSTALL_DIR}."
  prev="$(cat "${INSTALL_DIR}/.git/teleweave_prev_sha" 2>/dev/null || true)"
  [[ -n "$prev" ]] && git_ cat-file -e "${prev}^{commit}" 2>/dev/null \
    || die "No previous version recorded. (Only the last update can be rolled back.)"
  cur="$(git_ rev-parse HEAD)"
  [[ "$prev" != "$cur" ]] || die "Already on the previous version."
  [[ -z "$(git_ status --porcelain --untracked-files=no)" ]] \
    || die "Tracked local modifications present; commit or stash them first."
  confirm "Go back to ${prev:0:7} (currently ${cur:0:7})?" || die "Rollback aborted."
  OLD_VERSION="$(read_version)"
  git_ reset --keep "$prev" >/dev/null || die "git reset --keep failed."
  printf '%s\n' "$cur" >"${INSTALL_DIR}/.git/teleweave_prev_sha"
  ok "Code is now at ${prev:0:7}."
  exec env TELEWEAVE_PHASE=post TELEWEAVE_OLD_SHA="$cur" TELEWEAVE_ROLLBACK="" \
       TELEWEAVE_OLD_VERSION="$OLD_VERSION" bash "$SCRIPT_PATH" "${ORIG_ARGS[@]}"
}

# ─────────────────────── phase 2: environment & dependencies ─────────────────
venv_healthy() {
  [[ -x "$VENV_PY" ]] \
    && "$VENV_PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1
}

create_venv() {
  local py
  py="$(find_system_python)" || die "Python 3.11+ was not found. Run install.sh (it installs Python) or install it manually."
  [[ "$VENV_DIR" == "${INSTALL_DIR}/.venv" ]] || die "Refusing to touch unexpected venv path: ${VENV_DIR}"
  log "Creating virtual environment with $($py -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')..."
  rm -rf "$VENV_DIR"
  "$py" -m venv "$VENV_DIR" || die "Creating the virtual environment failed (on Debian/Ubuntu: apt install python3-venv)."
  [[ -x "$VENV_PY" || -x "${VENV_DIR}/Scripts/python.exe" ]] || die "Virtual environment is incomplete."
  [[ -x "$VENV_PY" ]] || VENV_PY="${VENV_DIR}/Scripts/python.exe"
  "$VENV_PY" -m pip install --disable-pip-version-check --no-input --retries 1 --timeout 15 -q --upgrade pip \
    >/dev/null 2>&1 || warn "pip self-upgrade failed; continuing with the bundled pip."
  VENV_REBUILT=1
  ok "Virtual environment ready."
}

ensure_venv() {
  if [[ "$RECREATE_VENV" == "1" ]]; then create_venv; return; fi
  if venv_healthy; then return 0; fi
  if [[ -e "$VENV_DIR" || -L "$VENV_DIR" ]]; then
    warn "The virtual environment is broken (usually after a Python upgrade). Rebuilding it."
  fi
  create_venv
}

deps_fingerprint() {
  "$VENV_PY" - "${INSTALL_DIR}/requirements.txt" <<'PY'
import hashlib, sys
h = hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest()
print(f"{h}|py{sys.version_info[0]}.{sys.version_info[1]}")
PY
}

termux_build_tools() {
  is_termux || return 0
  warn "Dependency build failed. Installing native build tools (clang, rust, ...) and retrying once."
  DEBIAN_FRONTEND=noninteractive pkg install -y clang make pkg-config libffi openssl rust binutils \
    >/dev/null 2>&1 || warn "Could not install every build tool."
}

pip_run() {
  local -a args=(-m pip install --disable-pip-version-check --no-input --prefer-binary --retries 2 --timeout 20 -r "${INSTALL_DIR}/requirements.txt")
  [[ "$UPGRADE_DEPS" == "1" ]] && args+=(--upgrade)
  [[ "$FORCE_DEPS" == "1" && "$RECREATE_VENV" != "1" && "$VENV_REBUILT" != "1" ]] && args+=(--force-reinstall)
  local plog="${STATE_DIR}/pip.log"
  if "$VENV_PY" "${args[@]}" >"$plog" 2>&1; then return 0; fi
  warn "pip failed. Last lines of ${plog}:"
  tail -n 20 "$plog" | indent >&2
  return 1
}

sync_dependencies() {
  local req="${INSTALL_DIR}/requirements.txt" stamp="${VENV_DIR}/.teleweave_deps" want have
  if [[ ! -f "$req" ]]; then warn "requirements.txt not found; dependency step skipped."; return 0; fi
  want="$(deps_fingerprint)"
  have="$(cat "$stamp" 2>/dev/null || true)"
  if [[ "$want" == "$have" && "$FORCE_DEPS" != "1" && "$UPGRADE_DEPS" != "1" ]]; then
    ok "Dependencies unchanged — pip skipped."
    return 0
  fi
  log "Installing dependencies (first run can take a few minutes on a phone)..."
  if ! pip_run; then
    termux_build_tools
    pip_run || die "Dependency installation failed. Retry later with: teleweave update --reinstall-deps"
  fi
  "$VENV_PY" -m pip check >/dev/null 2>&1 \
    || { "$VENV_PY" -m pip check >&2 || true; die "pip check found incompatible dependencies."; }
  printf '%s\n' "$want" >"$stamp"
  ok "Dependencies installed and consistent."
}

# Parse every project .py file (no imports executed, no bytecode written).
syntax_check() {
  local -a targets=()
  local f d
  for f in "${INSTALL_DIR}"/*.py; do [[ -f "$f" ]] && targets+=("$f"); done
  for d in "${INSTALL_DIR}"/*/; do [[ -f "${d}__init__.py" ]] && targets+=("${d%/}"); done
  [[ -f "${INSTALL_DIR}/main.py" ]] || die "main.py was not found in ${INSTALL_DIR}; the repository layout changed."
  "$VENV_PY" - "${targets[@]}" <<'PY' || die "Python syntax check failed (see errors above)."
import ast, pathlib, sys
bad = 0
for t in sys.argv[1:]:
    p = pathlib.Path(t)
    for f in ([p] if p.is_file() else sorted(p.rglob("*.py"))):
        try:
            ast.parse(f.read_bytes(), str(f))
        except SyntaxError as e:
            print(f"  {f}:{e.lineno}: {e.msg}", file=sys.stderr)
            bad += 1
sys.exit(1 if bad else 0)
PY
  ok "Python syntax check passed (parse only; imports are not executed)."
}

harden_permissions() {
  local d
  for d in Userbot/accounts accounts; do
    if [[ -d "${INSTALL_DIR}/${d}" ]]; then
      chmod 700 "${INSTALL_DIR}/${d}" 2>/dev/null || true
      find "${INSTALL_DIR}/${d}" -type d ! -perm 700 -exec chmod 700 {} + 2>/dev/null || true
      find "${INSTALL_DIR}/${d}" -type f ! -perm 600 -exec chmod 600 {} + 2>/dev/null || true
    fi
  done
  for d in Userbot/data data; do [[ -d "${INSTALL_DIR}/${d}" ]] && chmod 700 "${INSTALL_DIR}/${d}" 2>/dev/null || true; done
  for d in .env Userbot/.env; do [[ -f "${INSTALL_DIR}/${d}" ]] && chmod 600 "${INSTALL_DIR}/${d}" 2>/dev/null || true; done
  return 0
}

refresh_launcher() {
  [[ -f "${INSTALL_DIR}/install.sh" ]] || { warn "install.sh not found; launcher not refreshed."; return 0; }
  bash "${INSTALL_DIR}/install.sh" --launcher-only --quiet \
    || warn "Launcher refresh failed (the existing launcher keeps working)."
}

phase_post() {
  local old_sha="${TELEWEAVE_OLD_SHA:-}" changed=0
  OLD_VERSION="${TELEWEAVE_OLD_VERSION:-unknown}"
  ROLLBACK_SHA="${TELEWEAVE_ROLLBACK:-}"
  NEW_SHA="$(git_ rev-parse HEAD)"; NEW_VERSION="$(read_version)"
  OLD_SHA="${old_sha:-$NEW_SHA}"
  [[ "$NEW_SHA" != "$OLD_SHA" ]] && changed=1

  ensure_venv
  sync_dependencies
  if [[ "$changed" == "1" || "$VENV_REBUILT" == "1" ]]; then syntax_check; fi
  harden_permissions
  refresh_launcher

  ROLLBACK_SHA=""   # everything succeeded — disarm the rollback
  printf '\n%b%s%b\n' "$B" '──────────────────────────────────────────' "$R"
  if [[ "$changed" == "1" ]]; then
    printf '  Version: %s (%s) -> %s (%s)\n' "$OLD_VERSION" "${OLD_SHA:0:7}" "$NEW_VERSION" "${NEW_SHA:0:7}"
  else
    printf '  Version: %s (%s) — no code changes\n' "$NEW_VERSION" "${NEW_SHA:0:7}"
  fi
  printf '%b%s%b\n' "$B" '──────────────────────────────────────────' "$R"
  if [[ "$changed" == "1" ]]; then
    local lines
    lines="$(git_ log --oneline --no-merges -n 12 "${OLD_SHA}..${NEW_SHA}" 2>/dev/null || true)"
    if [[ -n "$lines" ]]; then printf 'What changed:\n'; printf '%s\n' "$lines" | indent; fi
    printf '  (undo with: teleweave update --rollback)\n'
  fi
  ok "Update completed. Run 'teleweave' to start the bot."
}

# ──────────────────────────────────── main ───────────────────────────────────
main() {
  parse_args "$@"
  if [[ "${TELEWEAVE_PHASE:-}" == "post" ]]; then
    acquire_lock
    phase_post
    return 0
  fi
  if [[ "$BACKUP_ONLY" == "1" ]]; then
    backup_user_data
    return 0
  fi
  acquire_lock
  if [[ "$ROLLBACK_CMD" == "1" ]]; then phase_rollback_cmd; return 0; fi
  phase_sync
}

main "$@"
exit 0
