#!/usr/bin/env bash
#
# install.sh — installer for TeleWeave/Userbot (Termux first; Debian/Ubuntu supported).
#
#   curl -fsSL https://raw.githubusercontent.com/parhamghahremani/TeleWeave/main/install.sh | bash
#   bash install.sh [options]
#
# What it does (only the missing parts are done, so re-running is cheap and safe):
#   1. Installs git / Python (Termux: pkg, Debian/Ubuntu: apt) if they are missing.
#   2. One-time migration of an old ~/userbot_own install (accounts, data, .env).
#   3. Clones the repository to ~/TeleWeave.
#   4. Hands over to update.sh, which builds .venv, installs dependencies,
#      checks syntax and (re)creates the `teleweave` launcher.
#
# Options:
#   --dir PATH         Install location (default: ~/TeleWeave, env TELEWEAVE_DIR).
#   --repo-url URL     Repository to clone (env TELEWEAVE_REPO_URL).
#   --branch NAME      Branch to clone (env TELEWEAVE_BRANCH; default: remote default).
#   --no-pkg           Do not touch system packages (env TELEWEAVE_SKIP_PKG=1).
#   --launcher-only    Only (re)write the `teleweave` launcher (used by update.sh).
#   --force, -y        Passed to update.sh (no confirmation prompts).
#   --quiet            Less output (with --launcher-only).
#   -h, --help         Show this help.
#
# The script body lives in main(); nothing runs until the whole file has been
# downloaded, so a truncated `curl | bash` can never execute half a script.

set -Eeuo pipefail
export GIT_TERMINAL_PROMPT=0

REPO_URL="${TELEWEAVE_REPO_URL:-https://github.com/parhamghahremani/TeleWeave.git}"
BRANCH_OPT="${TELEWEAVE_BRANCH:-}"
INSTALL_DIR="${TELEWEAVE_DIR:-}"
STATE_DIR="${TELEWEAVE_STATE:-${HOME}/.teleweave}"
LEGACY_DIR="${HOME}/userbot_own"
LAUNCHER_NAME="teleweave"
LAUNCHER_ALIAS="userbot"

SKIP_PKG="${TELEWEAVE_SKIP_PKG:-0}"
LAUNCHER_ONLY=0
QUIET=0
UPDATE_ARGS=()
PLATFORM="linux"
BIN_DIR=""
LOCK_HELD=""
STAGING=""

# ───────────────────────────────── output ────────────────────────────────────
if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  R=$'\033[0m'; B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; E=$'\033[31m'; C=$'\033[36m'
else
  R=""; B=""; G=""; Y=""; E=""; C=""
fi
log()  { [[ "$QUIET" == "1" ]] || printf '%b[install]%b %s\n' "$C" "$R" "$*"; }
ok()   { [[ "$QUIET" == "1" ]] || printf '%b[  OK   ]%b %s\n' "$G" "$R" "$*"; }
warn() { printf '%b[ WARN  ]%b %s\n' "$Y" "$R" "$*" >&2; }
die()  { printf '%b[ FAIL  ]%b %s\n' "$E" "$R" "$*" >&2; exit 1; }

on_error() {
  local rc=$? line="${BASH_LINENO[0]:-?}"
  printf '%b[ FAIL  ]%b install.sh stopped at line %s (exit %s).\n' "$E" "$R" "$line" "$rc" >&2
}
on_exit() {
  local rc=$?
  trap - EXIT ERR
  [[ -n "$STAGING" ]] && rm -rf "$STAGING"
  [[ -n "$LOCK_HELD" ]] && rm -rf "$LOCK_HELD"
  exit "$rc"
}
trap on_error ERR
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

usage() { sed -n '3,29p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

# ───────────────────────────── platform & locking ────────────────────────────
resolve_install_dir() {
  local self=""
  [[ -n "$INSTALL_DIR" ]] && return 0
  if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
    self="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
    if [[ -d "${self}/.git" && -f "${self}/update.sh" ]]; then INSTALL_DIR="$self"; return 0; fi
  fi
  INSTALL_DIR="${HOME}/TeleWeave"
}

detect_platform() {
  case "$(uname -s 2>/dev/null || echo unknown)" in
    MINGW*|MSYS*|CYGWIN*) PLATFORM="gitbash" ;;
    *)
      if [[ -n "${TERMUX_VERSION:-}" || "${PREFIX:-}" == *com.termux* ]] && command -v pkg >/dev/null 2>&1; then
        PLATFORM="termux"
      elif command -v apt-get >/dev/null 2>&1; then
        PLATFORM="debian"
      else
        PLATFORM="linux"
      fi ;;
  esac
  if [[ "$PLATFORM" == "termux" ]]; then
    BIN_DIR="${PREFIX:-/data/data/com.termux/files/usr}/bin"
  else
    BIN_DIR="${HOME}/.local/bin"
  fi
}

acquire_lock() {
  local dir="${STATE_DIR}/install.lock" pid=""
  mkdir -p "$STATE_DIR"; chmod 700 "$STATE_DIR" 2>/dev/null || true
  if ! mkdir "$dir" 2>/dev/null; then
    pid="$(cat "${dir}/pid" 2>/dev/null || true)"
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      die "Another install is running (PID ${pid})."
    fi
    warn "Removing a stale install lock (PID ${pid:-unknown} is gone)."
    rm -rf "$dir"; mkdir "$dir" || die "Could not create ${dir}."
  fi
  printf '%s\n' "$$" >"${dir}/pid"; LOCK_HELD="$dir"
}
release_lock() { [[ -n "$LOCK_HELD" ]] && rm -rf "$LOCK_HELD"; LOCK_HELD=""; return 0; }

find_python() {
  local c
  for c in python3 python; do
    if command -v "$c" >/dev/null 2>&1 \
       && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      printf '%s\n' "$c"; return 0
    fi
  done
  return 1
}

# ──────────────────────────────── system packages ────────────────────────────
ensure_system_packages() {
  local -a missing=() sudo=()
  if [[ "$SKIP_PKG" == "1" ]]; then log "Skipping system packages (--no-pkg)."; return 0; fi

  case "$PLATFORM" in
    termux)
      command -v git    >/dev/null 2>&1 || missing+=(git)
      command -v python >/dev/null 2>&1 || missing+=(python)
      python -m pip --version >/dev/null 2>&1 || missing+=(python-pip)
      if ((${#missing[@]})); then
        log "Installing: ${missing[*]}"
        pkg update -y </dev/null >/dev/null 2>&1 || warn "'pkg update' failed (mirror problem? try: termux-change-repo). Continuing."
        DEBIAN_FRONTEND=noninteractive pkg install -y "${missing[@]}" </dev/null \
          || die "Package installation failed. Try 'termux-change-repo', then re-run the installer."
      fi ;;
    debian)
      command -v git     >/dev/null 2>&1 || missing+=(git)
      command -v python3 >/dev/null 2>&1 || missing+=(python3)
      python3 -c 'import venv, ensurepip' >/dev/null 2>&1 || missing+=(python3-venv python3-pip)
      if ((${#missing[@]})); then
        if [[ "$(id -u)" -ne 0 ]]; then
          command -v sudo >/dev/null 2>&1 || die "Need root to install: ${missing[*]}. Install them and re-run."
          sudo=(sudo)
        fi
        log "Installing: ${missing[*]}"
        "${sudo[@]}" apt-get update -qq </dev/null || warn "apt-get update failed; continuing."
        DEBIAN_FRONTEND=noninteractive "${sudo[@]}" apt-get install -y "${missing[@]}" </dev/null \
          || die "apt-get install failed."
      fi ;;
    *)
      command -v git >/dev/null 2>&1 || die "git is required. Install it and re-run."
      ;;
  esac

  command -v git >/dev/null 2>&1 || die "git is still missing after installation."
  find_python >/dev/null \
    || die "Python 3.11 or newer is required (found: $(python3 --version 2>&1 || python --version 2>&1 || echo none))."
}

# ───────────────────────────── legacy migration (one-time) ───────────────────
legacy_running_pids() {
  local pid cwd
  command -v pgrep >/dev/null 2>&1 || return 0
  for pid in $(pgrep -f 'main\.py' 2>/dev/null || true); do
    cwd="$(readlink "/proc/${pid}/cwd" 2>/dev/null || true)"
    if [[ "$cwd" == "$LEGACY_DIR" || "$cwd" == "${LEGACY_DIR}"/* ]]; then printf '%s ' "$pid"; fi
  done
  return 0
}

migrate_legacy() {
  [[ -d "$LEGACY_DIR" ]] || return 0
  [[ "$INSTALL_DIR" == "${HOME}/TeleWeave" ]] || return 0
  if [[ -e "$INSTALL_DIR" ]]; then
    warn "Old folder ${LEGACY_DIR} still exists next to ${INSTALL_DIR}; leaving it untouched."
    return 0
  fi

  log "Old installation found at ${LEGACY_DIR} — migrating accounts, data and .env."
  local running; running="$(legacy_running_pids)"
  [[ -z "$running" ]] || die "The old bot is still running (PID ${running}). Stop it, then re-run."
  command -v pgrep >/dev/null 2>&1 || warn "pgrep not found: make sure the old bot is stopped."

  if ! command -v diff >/dev/null 2>&1; then
    [[ "$PLATFORM" == "termux" ]] && pkg install -y diffutils </dev/null >/dev/null 2>&1
    command -v diff >/dev/null 2>&1 || die "'diff' is required for the migration (Termux: pkg install diffutils)."
  fi
  local -A SRC=()
  pick_source() {   # <dest> <candidate>...  (candidates may both exist only if identical)
    local dest="$1" c found=""; shift
    for c in "$@"; do
      [[ -e "${LEGACY_DIR}/${c}" ]] || continue
      if [[ -z "$found" ]]; then
        found="$c"
      elif ! diff -rq -- "${LEGACY_DIR}/${found}" "${LEGACY_DIR}/${c}" >/dev/null 2>&1; then
        die "Conflict: '${found}' and '${c}' both exist in ${LEGACY_DIR} and differ. Merge them by hand, then re-run."
      fi
    done
    [[ -z "$found" ]] || SRC["$dest"]="$found"
    return 0
  }
  pick_source Userbot/accounts Userbot/accounts accounts
  pick_source Userbot/data     Userbot/data     data
  pick_source .env             .env             Userbot/.env

  local dest src special
  for dest in "${!SRC[@]}"; do
    special="$(find "${LEGACY_DIR}/${SRC[$dest]}" \( -type l -o -type p -o -type s -o -type b -o -type c \) -print -quit 2>/dev/null || true)"
    [[ -z "$special" ]] || die "Unsupported entry (symlink/socket/device) in legacy data: ${special}. Remove it and re-run."
  done

  acquire_lock
  STAGING="${INSTALL_DIR}.staging"
  rm -rf "$STAGING"
  log "Cloning the repository into a staging folder..."
  git clone --quiet --single-branch ${BRANCH_OPT:+--branch "$BRANCH_OPT"} "$REPO_URL" "$STAGING" </dev/null \
    || die "git clone failed. Check your network."
  [[ -f "${STAGING}/main.py" ]] || die "The cloned repository does not look like TeleWeave (main.py missing)."

  for dest in "${!SRC[@]}"; do
    src="${LEGACY_DIR}/${SRC[$dest]}"
    mkdir -p "$(dirname "${STAGING}/${dest}")"
    rm -rf "${STAGING:?}/${dest}"
    cp -a -- "$src" "${STAGING}/${dest}" || die "Copying ${SRC[$dest]} failed."
    diff -rq -- "$src" "${STAGING}/${dest}" >/dev/null 2>&1 || die "Verification failed for ${dest}; nothing was changed."
    ok "Copied and verified ${SRC[$dest]} -> ${dest}"
  done
  ((${#SRC[@]})) || warn "No accounts/data/.env found in the old folder."

  mv -- "$STAGING" "$INSTALL_DIR"; STAGING=""
  local keep
  keep="${LEGACY_DIR}.migrated-$(date +%Y%m%d-%H%M%S)"
  if mv -- "$LEGACY_DIR" "$keep"; then
    ok "Migration complete. The old folder was kept as ${keep} (delete it once everything works)."
  else
    warn "Migration complete, but ${LEGACY_DIR} could not be renamed. You can delete it manually."
  fi
  release_lock
}

# ───────────────────────────── launcher generation ───────────────────────────
write_launcher() {
  local dest="${BIN_DIR}/${LAUNCHER_NAME}" tmp alias_path="${BIN_DIR}/${LAUNCHER_ALIAS}"
  mkdir -p "$BIN_DIR" || die "Cannot create ${BIN_DIR}."
  tmp="$(mktemp "${dest}.XXXXXX")" || die "Cannot write to ${BIN_DIR}."
  {
    printf '#!/usr/bin/env bash\n'
    printf '# Generated by install.sh. Do not edit: it is rewritten on every `teleweave update`.\n'
    printf 'INSTALL_DIR=%q\n' "$INSTALL_DIR"
    printf 'STATE_DIR=%q\n' "$STATE_DIR"
    printf 'IS_TERMUX=%q\n' "$([[ "$PLATFORM" == "termux" ]] && echo 1 || echo 0)"
    cat <<'LAUNCHER_EOF'
set -u
UPDATE_SH="${INSTALL_DIR}/update.sh"
PID_FILE="${STATE_DIR}/bot.pid"
LOG_DIR="${STATE_DIR}/logs"
LOG_FILE="${LOG_DIR}/bot.log"
SELF="$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || printf '%s' "${BASH_SOURCE[0]}")"

if [[ -x "${INSTALL_DIR}/.venv/bin/python" ]]; then VENV_PY="${INSTALL_DIR}/.venv/bin/python"
elif [[ -x "${INSTALL_DIR}/.venv/Scripts/python.exe" ]]; then VENV_PY="${INSTALL_DIR}/.venv/Scripts/python.exe"
else VENV_PY="${INSTALL_DIR}/.venv/bin/python"; fi

if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  R=$'\033[0m'; B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; E=$'\033[31m'; C=$'\033[36m'
else R=""; B=""; G=""; Y=""; E=""; C=""; fi
info() { printf '%b[teleweave]%b %s\n' "$C" "$R" "$*"; }
good() { printf '%b[  OK  ]%b %s\n' "$G" "$R" "$*"; }
warn() { printf '%b[ WARN ]%b %s\n' "$Y" "$R" "$*" >&2; }
bad()  { printf '%b[ FAIL ]%b %s\n' "$E" "$R" "$*" >&2; }

version() { local v=unknown; [[ -f "${INSTALL_DIR}/VERSION" ]] && IFS= read -r v <"${INSTALL_DIR}/VERSION"; printf '%s\n' "${v:-unknown}"; }

[[ -d "${INSTALL_DIR}" ]] || { bad "Installation not found at ${INSTALL_DIR}. Re-run install.sh."; exit 1; }
cd "${INSTALL_DIR}" || exit 1
export PYTHONDONTWRITEBYTECODE=1

need_env() {
  [[ -x "$VENV_PY" ]] || { bad "Python environment is missing or broken. Run: teleweave update"; return 1; }
}

pause() { [[ -t 0 ]] && { printf '\n  Press Enter to continue... '; read -r _ || true; }; return 0; }
clear_screen() { [[ -t 1 ]] && { clear 2>/dev/null || printf '\033[2J\033[H'; }; return 0; }
read_key() { local k=""; IFS= read -rsn1 k || k=q; printf '%s' "$k"; }
need_tty() { [[ -t 0 && -t 1 ]] || { bad "The menu needs an interactive terminal. Use: teleweave help"; exit 1; }; }

# ── Termux wake lock (keeps the bot alive with the screen off) ───────────────
WAKE=0
wake_lock()   { if [[ "$IS_TERMUX" == 1 ]] && command -v termux-wake-lock >/dev/null 2>&1; then termux-wake-lock >/dev/null 2>&1 && WAKE=1; fi; return 0; }
wake_unlock() { if [[ "$WAKE" == 1 ]]; then termux-wake-unlock >/dev/null 2>&1; WAKE=0; fi; return 0; }

# ── bot process helpers ──────────────────────────────────────────────────────
daemon_pid() {
  local pid; pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null && printf '%s' "$pid"
  return 0
}
bot_pids() {
  local pid cwd
  command -v pgrep >/dev/null 2>&1 || return 0
  for pid in $(pgrep -f 'main\.py' 2>/dev/null || true); do
    [[ "$pid" == "$$" ]] && continue
    cwd="$(readlink "/proc/${pid}/cwd" 2>/dev/null || true)"
    [[ "$cwd" == "$INSTALL_DIR" ]] && printf '%s\n' "$pid"
  done
  return 0
}
bot_pid_list() { bot_pids | xargs; }

# ── run the bot (foreground or background) with crash-restart ────────────────
BG_MODE=0; STOP=0; CHILD=""
run_child() {
  if [[ "$BG_MODE" == 1 ]]; then
    "$VENV_PY" main.py "$@" </dev/null &
    CHILD=$!
    while :; do wait "$CHILD"; RC=$?; kill -0 "$CHILD" 2>/dev/null || break; done
    CHILD=""
  else
    # Foreground (no '&'): keeps Ctrl+C and the terminal working normally.
    "$VENV_PY" main.py "$@"; RC=$?
  fi
}

cleanup_run() { wake_unlock; [[ "$BG_MODE" == 1 ]] && rm -f "$PID_FILE"; return 0; }

run_loop() {
  local restart=1 fails=0 delay=3 started dur
  while [[ "${1:-}" == --* ]]; do
    case "$1" in
      --no-restart) restart=0 ;;
      --) shift; break ;;
      *) bad "Unknown run option: $1"; return 2 ;;
    esac; shift
  done
  need_env || return 1
  wake_lock; trap cleanup_run EXIT
  trap 'STOP=1' INT
  trap 'STOP=1; [[ -n "$CHILD" ]] && kill -TERM "$CHILD" 2>/dev/null' TERM
  STOP=0; RC=0
  while :; do
    started=$SECONDS
    run_child "$@"
    dur=$((SECONDS - started))
    [[ "$STOP" == 1 ]] && break
    case "$RC" in 0|130|143) break ;; esac
    [[ "$restart" == 1 ]] || break
    if (( dur < 30 )); then fails=$((fails + 1)); else fails=0; delay=3; fi
    if (( fails >= 5 )); then bad "The bot crashed ${fails} times in a row within 30 s each. Giving up (exit ${RC})."; break; fi
    warn "Bot exited with code ${RC} after ${dur}s. Restarting in ${delay}s (Ctrl+C to cancel)..."
    sleep "$delay" || break
    [[ "$STOP" == 1 ]] && break
    delay=$((delay * 2)); (( delay > 60 )) && delay=60
  done
  return "$RC"
}

cmd_run() { run_loop "$@"; }

cmd_start() {
  local pid; pid="$(daemon_pid)"
  [[ -z "$pid" ]] || { warn "Already running in background (PID ${pid})."; return 0; }
  [[ -z "$(bot_pids)" ]] || { bad "A bot process is already running here (PID $(bot_pid_list)). Stop it first."; return 1; }
  need_env || return 1
  mkdir -p "$LOG_DIR"; chmod 700 "$STATE_DIR" 2>/dev/null || true
  if [[ -f "$LOG_FILE" && "$(wc -c <"$LOG_FILE")" -gt 5242880 ]]; then mv -f "$LOG_FILE" "${LOG_FILE}.1"; fi
  nohup bash "$SELF" __daemon "$@" >>"$LOG_FILE" 2>&1 </dev/null &
  printf '%s\n' "$!" >"$PID_FILE"
  sleep 2
  if kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
    good "Started in background (PID $(cat "$PID_FILE")). Log: teleweave logs -f"
  else
    bad "The bot stopped right after starting. Last log lines:"; tail -n 15 "$LOG_FILE" >&2; rm -f "$PID_FILE"; return 1
  fi
}

cmd_stop() {
  local pid; pid="$(daemon_pid)"
  if [[ -z "$pid" ]]; then
    rm -f "$PID_FILE"
    [[ -z "$(bot_pids)" ]] && { info "The bot is not running in the background."; return 0; }
    warn "A bot is running in a terminal (PID $(bot_pid_list)); stop it there with Ctrl+C."; return 0
  fi
  info "Stopping PID ${pid} (waiting for a clean shutdown)..."
  kill -TERM "$pid" 2>/dev/null || true
  for _ in $(seq 1 30); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
  if kill -0 "$pid" 2>/dev/null; then
    warn "Still running after 30 s; forcing."
    command -v pkill >/dev/null 2>&1 && pkill -KILL -P "$pid" 2>/dev/null
    kill -KILL "$pid" 2>/dev/null || true
  fi
  rm -f "$PID_FILE"; good "Stopped."
}

cmd_status() {
  local pid up; pid="$(daemon_pid)"
  printf 'Version : %s\n' "$(version)"
  if [[ -n "$pid" ]]; then
    up="$(ps -o etime= -p "$pid" 2>/dev/null | tr -d ' ' || true)"
    printf 'Status  : running in background (PID %s%s)\n' "$pid" "${up:+, up ${up}}"
  elif [[ -n "$(bot_pids)" ]]; then
    printf 'Status  : running in a terminal (PID %s)\n' "$(bot_pid_list)"
  else
    printf 'Status  : stopped\n'
  fi
  [[ -f "$LOG_FILE" ]] && printf 'Log     : %s\n' "$LOG_FILE"
  return 0
}

cmd_logs() {
  [[ -f "$LOG_FILE" ]] || { info "No background log yet (${LOG_FILE})."; return 0; }
  if [[ "${1:-}" == "-f" ]]; then tail -n 50 -f "$LOG_FILE"; else tail -n "${1:-100}" "$LOG_FILE"; fi
}

cmd_add() {
  need_env || return 1
  if [[ -f add_account.py ]]; then "$VENV_PY" add_account.py "$@"
  else "$VENV_PY" -m Userbot.account_management.cli "$@"; fi
}
cmd_settings() { need_env || return 1; "$VENV_PY" settings.py "$@"; }
cmd_update()   { bash "$UPDATE_SH" "$@"; }
cmd_backup()   { bash "$UPDATE_SH" --backup-only; }
cmd_reinstall(){ bash "$UPDATE_SH" --recreate-venv "$@"; }

cmd_doctor() {
  local fails=0 warns=0 out n
  chk_ok()   { good "$*"; }
  chk_warn() { warn "$*"; warns=$((warns + 1)); }
  chk_fail() { bad "$*"; fails=$((fails + 1)); }

  printf '%bTeleWeave doctor%b  (v%s)\n' "$B" "$R" "$(version)"
  [[ -d .git ]] && chk_ok "Git repository present" || chk_fail "Not a Git repository"
  if [[ -x "$VENV_PY" ]] && "$VENV_PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    chk_ok "Python $("$VENV_PY" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])') in .venv"
    if out="$("$VENV_PY" -m pip check 2>&1)"; then chk_ok "pip check: dependencies consistent"
    else chk_fail "pip check failed: ${out%%$'\n'*}  -> teleweave update --reinstall-deps"; fi
    if out="$("$VENV_PY" - <<'PY' 2>/dev/null
import re, sys, importlib.metadata as md
missing = []
for line in open("requirements.txt", encoding="utf-8"):
    line = line.split("#")[0].strip()
    if not line:
        continue
    name = re.split(r"[<>=!~\[; ]", line, 1)[0]
    try:
        md.version(name)
    except md.PackageNotFoundError:
        missing.append(name)
print(", ".join(missing))
sys.exit(1 if missing else 0)
PY
)"; then chk_ok "All packages from requirements.txt are installed"
    else chk_fail "Missing packages: ${out:-unknown}  -> teleweave update --reinstall-deps"; fi
  else
    chk_fail "Virtual environment missing or broken  -> teleweave update"
  fi
  [[ -f .env ]] && chk_ok ".env present" || chk_warn ".env not found (copy .env.example to .env and fill it in)"
  if [[ -f .env ]] && [[ -n "$(find .env -perm /077 2>/dev/null)" ]]; then chk_warn ".env is readable by other users (chmod 600 .env)"; fi
  n=0
  if [[ -d Userbot/accounts ]]; then n="$(find Userbot/accounts -mindepth 1 -maxdepth 1 -type d 2>/dev/null | wc -l | tr -d ' ')"; fi
  (( n > 0 )) && chk_ok "${n} account folder(s) found" || chk_warn "No accounts yet  -> teleweave add"
  out="$(git status --porcelain --untracked-files=no 2>/dev/null | wc -l | tr -d ' ')"
  (( out == 0 )) && chk_ok "No local code modifications" || chk_warn "${out} locally modified tracked file(s); 'teleweave update' will ask to stash them"
  n="$(df -Pk . 2>/dev/null | awk 'NR==2 {print $4}')"
  if [[ -n "$n" ]] && (( n < 204800 )); then chk_warn "Low disk space: $((n / 1024)) MB free"; else chk_ok "Disk space OK"; fi
  if [[ "$IS_TERMUX" == 1 ]]; then
    command -v termux-wake-lock >/dev/null 2>&1 && chk_ok "termux-wake-lock available" || chk_warn "termux-wake-lock missing (pkg install termux-tools)"
    chk_ok "Tip: exclude Termux from battery optimisation so Android does not kill the bot"
  fi
  if command -v curl >/dev/null 2>&1; then
    if curl -fsS -m 8 -o /dev/null https://core.telegram.org 2>/dev/null; then chk_ok "Direct internet/Telegram web reachable"
    else chk_warn "Direct access to telegram.org failed (normal if you use a proxy/Cloudflare mode; check with: teleweave settings test)"; fi
  fi
  if [[ -n "$(daemon_pid)" || -n "$(bot_pids)" ]]; then chk_ok "Bot is running"; else chk_ok "Bot is stopped"; fi
  printf '\n%d problem(s), %d warning(s).\n' "$fails" "$warns"
  (( fails == 0 ))
}

# ── menus ────────────────────────────────────────────────────────────────────
run_and_pause() { "$@"; local rc=$?; pause; return "$rc"; }

settings_menu() {
  local k
  while :; do
    clear_screen
    printf '  ==============================================================\n'
    printf '                     CONNECTION SETTINGS\n'
    printf '  ==============================================================\n\n'
    printf '    [1] Show current settings\n    [2] Change connection mode\n    [3] Test connection\n    [4] Back\n\n'
    printf '  Your choice [1-4]: '; k="$(read_key)"; printf '\n'
    case "$k" in
      1) run_and_pause cmd_settings show ;;
      2) settings_mode_menu ;;
      3) run_and_pause cmd_settings test ;;
      4|q) return 0 ;;
    esac
  done
}

settings_mode_menu() {
  local k
  while :; do
    clear_screen
    printf '  ==============================================================\n'
    printf '                   CHANGE CONNECTION MODE\n'
    printf '  ==============================================================\n\n'
    printf '    [1] Direct connection\n    [2] SOCKS5 proxy\n'
    printf '    [3] Cloudflare - without Worker (official endpoints)\n'
    printf '    [4] Cloudflare - with Worker\n    [5] Back\n\n'
    printf '  Your choice [1-5]: '; k="$(read_key)"; printf '\n'
    case "$k" in
      1) run_and_pause cmd_settings set-direct ;;
      2) run_and_pause cmd_settings set-socks5 ;;
      3) run_and_pause cmd_settings set-cf-no-worker ;;
      4) run_and_pause cmd_settings set-cf-worker ;;
      5|q) return 0 ;;
    esac
  done
}

tools_menu() {
  local k
  while :; do
    clear_screen
    printf '  ==============================================================\n'
    printf '                    BACKGROUND && TOOLS\n'
    printf '  ==============================================================\n\n'
    printf '    [1] Start in background     [4] Show log (last 100 lines)\n'
    printf '    [2] Stop background bot     [5] Doctor (health check)\n'
    printf '    [3] Status                  [6] Back up accounts/data/.env\n'
    printf '                                [7] Back\n\n'
    printf '  Your choice [1-7]: '; k="$(read_key)"; printf '\n'
    case "$k" in
      1) run_and_pause cmd_start ;;
      2) run_and_pause cmd_stop ;;
      3) run_and_pause cmd_status ;;
      4) run_and_pause cmd_logs 100 ;;
      5) run_and_pause cmd_doctor ;;
      6) run_and_pause cmd_backup ;;
      7|q) return 0 ;;
    esac
  done
}

main_menu() {
  local k
  need_tty
  while :; do
    clear_screen
    printf '  ==============================================================\n'
    printf '          TELEWEAVE/USERBOT  -  CONTROL  MENU  (v%s)\n' "$(version)"
    printf '  ==============================================================\n\n'
    printf '    [1] Run the bot\n    [2] Manage accounts\n    [3] Connection settings\n'
    printf '    [4] Update\n    [5] Background & tools\n    [6] Quit\n\n'
    printf '  --------------------------------------------------------------\n'
    printf '   Tip: press Ctrl+C while the bot runs to stop it and return here.\n'
    printf '  --------------------------------------------------------------\n\n'
    printf '  Your choice [1-6]: '; k="$(read_key)"; printf '\n'
    case "$k" in
      1) ( cmd_run ); pause ;;
      2) ( cmd_add ); pause ;;
      3) settings_menu ;;
      4) run_and_pause cmd_update ;;
      5) tools_menu ;;
      6|q) return 0 ;;
    esac
  done
}

print_help() {
  cat <<HELP
TeleWeave/Userbot control  (v$(version))

Usage: teleweave [command] [args...]      (alias: userbot)

  (none)                 Interactive menu
  run [--no-restart]     Run the bot in this terminal; restarts it after a crash
                         (backoff, gives up after 5 quick crashes); Termux wake-lock
  start | stop | restart Run the bot in the background (log: ${LOG_FILE})
  status                 Show whether the bot is running
  logs [-f | N]          Show the background log (-f follows it)
  add                    Manage accounts
  settings [cmd]         Connection settings menu, or one of:
                           show | set-direct | set-socks5 [host port [user] [pass]]
                           set-cf-no-worker | set-cf-worker [domain] | test
  update [options]       Update code and dependencies (--check, --force, --rollback, ...)
  reinstall              Rebuild the Python environment from scratch
  backup                 Back up accounts/data/.env to ${STATE_DIR}/backups
  doctor                 Health check
  version                Show the version
  help                   This text

Your accounts/, data/ and .env are never touched by updates.
HELP
}

# ── dispatch ─────────────────────────────────────────────────────────────────
cmd="${1:-menu}"; [[ $# -gt 0 ]] && shift
case "$cmd" in
  menu)                 main_menu ;;
  run)                  cmd_run "$@" ;;
  __daemon)             BG_MODE=1; echo $$ >"$PID_FILE"; run_loop "$@" ;;
  start)                cmd_start "$@" ;;
  stop)                 cmd_stop ;;
  restart)              cmd_stop; cmd_start "$@" ;;
  status)               cmd_status ;;
  logs)                 cmd_logs "$@" ;;
  add)                  cmd_add "$@" ;;
  settings)             if [[ $# -eq 0 && -t 0 ]]; then settings_menu; else cmd_settings "$@"; fi ;;
  update)               cmd_update "$@" ;;
  reinstall)            cmd_reinstall "$@" ;;
  backup)               cmd_backup ;;
  doctor)               cmd_doctor ;;
  version|-v|--version) printf 'TeleWeave/Userbot version %s\n' "$(version)" ;;
  help|-h|--help)       print_help ;;
  *) bad "Unknown command: ${cmd}"; print_help; exit 1 ;;
esac
LAUNCHER_EOF
  } >"$tmp"
  chmod 755 "$tmp"
  if [[ -f "$dest" ]] && cmp -s "$tmp" "$dest"; then
    rm -f "$tmp"; ok "Launcher already up to date: ${dest}"
  else
    mv -f "$tmp" "$dest"; ok "Launcher written: ${dest}"
  fi
  if [[ -L "$alias_path" || ! -e "$alias_path" ]]; then ln -sfn "$LAUNCHER_NAME" "$alias_path" 2>/dev/null || true; fi
}

# ─────────────────────────────────── main ────────────────────────────────────
parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dir)           INSTALL_DIR="${2:?--dir needs a path}"; shift ;;
      --repo-url)      REPO_URL="${2:?--repo-url needs a URL}"; shift ;;
      --branch)        BRANCH_OPT="${2:?--branch needs a name}"; shift ;;
      --no-pkg)        SKIP_PKG=1 ;;
      --launcher-only) LAUNCHER_ONLY=1 ;;
      --quiet)         QUIET=1 ;;
      --force|-y|--yes) UPDATE_ARGS+=("$1") ;;
      -h|--help)       usage; exit 0 ;;
      *) printf 'Unknown option: %s\n\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
    shift
  done
}

main() {
  parse_args "$@"
  resolve_install_dir
  detect_platform

  if [[ "$LAUNCHER_ONLY" == "1" ]]; then write_launcher; return 0; fi

  printf '%b%s%b\n' "$B" "TeleWeave/Userbot installer  (${PLATFORM})" "$R"
  ensure_system_packages
  migrate_legacy

  local fresh=0 sha
  if [[ -d "${INSTALL_DIR}/.git" ]]; then
    log "Existing installation found at ${INSTALL_DIR}."
  elif [[ -e "$INSTALL_DIR" ]]; then
    die "${INSTALL_DIR} exists but is not a TeleWeave Git checkout. Move it away and re-run."
  else
    acquire_lock
    log "Cloning ${REPO_URL} ..."
    STAGING="${INSTALL_DIR}.partial"
    rm -rf "$STAGING"
    git clone --quiet --single-branch ${BRANCH_OPT:+--branch "$BRANCH_OPT"} "$REPO_URL" "$STAGING" </dev/null \
      || die "git clone failed. Check your network and the repository URL."
    mv -- "$STAGING" "$INSTALL_DIR"; STAGING=""
    release_lock
    fresh=1
    ok "Repository cloned to ${INSTALL_DIR}"
  fi

  [[ -f "${INSTALL_DIR}/update.sh" ]] || die "update.sh is missing from ${INSTALL_DIR}; the repository looks incomplete."

  if [[ "$fresh" == "1" ]]; then
    # Brand-new clone: skip the (pointless) fetch and go straight to environment setup.
    sha="$(git -C "$INSTALL_DIR" rev-parse HEAD)"
    TELEWEAVE_PHASE=post TELEWEAVE_OLD_SHA="$sha" TELEWEAVE_ROLLBACK="" TELEWEAVE_OLD_VERSION="new" \
      bash "${INSTALL_DIR}/update.sh" "${UPDATE_ARGS[@]}" </dev/null
  else
    bash "${INSTALL_DIR}/update.sh" "${UPDATE_ARGS[@]}" </dev/null
  fi

  printf '\n%bInstallation finished.%b\n' "$B" "$R"
  printf '  Start the menu :  %s\n  Run the bot    :  %s run\n  Add an account :  %s add\n' \
    "$LAUNCHER_NAME" "$LAUNCHER_NAME" "$LAUNCHER_NAME"
  case ":${PATH}:" in
    *":${BIN_DIR}:"*) ;;
    *) warn "${BIN_DIR} is not in your PATH. Add it:  echo 'export PATH=\"${BIN_DIR}:\$PATH\"' >> ~/.bashrc && source ~/.bashrc" ;;
  esac
}

main "$@"
exit 0
