@echo off
setlocal EnableExtensions
chcp 65001 >nul

rem ================================================================
rem  Interactive launcher for TeleWeave/Userbot (Windows).
rem
rem  Menu (no arguments):
rem    [1] Run the bot             -> main.py
rem    [2] Manage accounts         -> python -m Userbot.account_management.cli
rem    [3] Connection settings     -> sub-menu (show / change mode / test)
rem    [4] Exit
rem  While a task runs, press Ctrl+C to stop it and return to the menu
rem  (answer "N" to the "Terminate batch job (Y/N)?" prompt).
rem
rem  Command line (runs the task, returns its exit code, no menu):
rem    run.bat run                      run the bot
rem    run.bat add                      account management
rem    run.bat settings [cmd [args]]    connection settings
rem    run.bat update [--check]         safe update (--check = report only)
rem    run.bat reinstall                rebuild .venv (if any) + reinstall packages
rem    run.bat version | help
rem
rem  Python is taken from .venv\Scripts\python.exe when that exists,
rem  otherwise from "python" / "py -3". Python 3.11+ is required.
rem  accounts\, data\ and .env are never touched by update/reinstall.
rem
rem  NOTE: keep this file saved with Windows (CRLF) line endings.
rem ================================================================

rem Always work from the folder this .bat lives in.
cd /d "%~dp0"

rem Do not litter the project with __pycache__ folders.
set "PYTHONDONTWRITEBYTECODE=1"

rem Version comes from the VERSION file - nothing to edit here per release.
set "APP_VERSION=unknown"
if exist VERSION set /p APP_VERSION=<VERSION
title TeleWeave/Userbot Control Menu v%APP_VERSION%

set "CLI="
set "RC=0"
set "FORCEDEPS="
set "CLI_CHECK="
set "MERGED="
if not "%~1"=="" set "CLI=1"

rem --- Commands that do not need Python ---
if /i "%~1"=="version" goto :version
if /i "%~1"=="help"    goto :help
if /i "%~1"=="-h"      goto :help
if /i "%~1"=="--help"  goto :help

call :find_python
if errorlevel 1 (
    if not defined CLI pause
    exit /b 1
)

rem --- Dispatch on the first argument ---
if "%~1"=="" goto :menu
if /i "%~1"=="run"       goto :bot
if /i "%~1"=="add"       goto :accounts
if /i "%~1"=="settings"  goto :settings_dispatch
if /i "%~1"=="update"    goto :update
if /i "%~1"=="reinstall" goto :reinstall
echo Unknown command: %~1
echo Usage: run.bat [run ^| add ^| settings [command] ^| update [--check] ^| reinstall ^| version ^| help]
exit /b 1

rem ================================================================
rem  Finish a task: in command-line mode return its exit code,
rem  in menu mode wait for a key and go back to the main menu.
rem ================================================================
:finish
if defined CLI exit /b %RC%
pause
goto :menu

rem ================================================================
rem  Main menu
rem ================================================================
:menu
cls
echo  ==============================================================
echo           TELEWEAVE/USERBOT  -  CONTROL  MENU  (v%APP_VERSION%)
echo  ==============================================================
echo.
echo    [1] Run the bot
echo    [2] Manage accounts
echo    [3] Connection settings
echo    [4] Exit
echo.
echo  --------------------------------------------------------------
echo   Tip: while a task is running, press Ctrl+C to stop it and
echo   return to the menu - answer "N" to the "Terminate batch job?"
echo   prompt.
echo  --------------------------------------------------------------
echo.
choice /C 1234 /N /M "  Your choice [1-4]: "

if errorlevel 4 goto :quit
if errorlevel 3 goto :settings
if errorlevel 2 goto :accounts
if errorlevel 1 goto :bot
goto :menu

:bot
echo.
echo  -- Starting the bot (main.py) ... press Ctrl+C to stop --
echo.
cmd /c %PY% main.py
set "RC=%errorlevel%"
goto :finish

:accounts
echo.
echo  -- Starting account manager ... press Ctrl+C to stop --
echo.
cmd /c %PY% -m Userbot.account_management.cli
set "RC=%errorlevel%"
goto :finish

rem ================================================================
rem  Connection settings
rem ================================================================
:settings_dispatch
shift
if "%~1"=="" goto :settings
set "SARGS="
:sargs_loop
if "%~1"=="" goto :sargs_done
set SARGS=%SARGS% "%~1"
shift
goto :sargs_loop
:sargs_done
%PY% settings.py %SARGS%
set "RC=%errorlevel%"
goto :finish

:settings
cls
echo  ==============================================================
echo                     CONNECTION SETTINGS
echo  ==============================================================
echo.
echo    [1] Show current settings
echo    [2] Change connection mode
echo    [3] Test connection
echo    [4] Back to main menu
echo.
choice /C 1234 /N /M "  Your choice [1-4]: "

if errorlevel 4 goto :menu
if errorlevel 3 goto :settings_test
if errorlevel 2 goto :settings_mode
goto :settings_show

:settings_show
%PY% settings.py show
pause
goto :settings

:settings_mode
cls
echo  ==============================================================
echo                   CHANGE CONNECTION MODE
echo  ==============================================================
echo.
echo    [1] Direct connection
echo    [2] SOCKS5 proxy
echo    [3] Cloudflare - without Worker (official endpoints)
echo    [4] Cloudflare - with Worker
echo    [5] Back to Connection Settings
echo.
choice /C 12345 /N /M "  Your choice [1-5]: "

if errorlevel 5 goto :settings
if errorlevel 4 goto :settings_cf_worker
if errorlevel 3 goto :settings_cf_noworker
if errorlevel 2 goto :settings_socks5
goto :settings_direct

:settings_direct
%PY% settings.py set-direct
pause
goto :settings_mode

:settings_socks5
%PY% settings.py set-socks5
pause
goto :settings_mode

:settings_cf_noworker
%PY% settings.py set-cf-no-worker
pause
goto :settings_mode

:settings_cf_worker
%PY% settings.py set-cf-worker
pause
goto :settings_mode

:settings_test
%PY% settings.py test
pause
goto :settings

rem ================================================================
rem  Update: fast-forward only, never touches accounts\ data\ .env
rem ================================================================
:update
set "MERGED="
set "FORCEDEPS="
set "CLI_CHECK="
set "UMSG="
if /i "%~2"=="--check" set "CLI_CHECK=1"
echo.
echo  -- Safe update (fast-forward only) --
echo.
where git >nul 2>nul
if errorlevel 1 set "UMSG=Git is not installed or not in PATH." & goto :upd_fail
if not exist ".git" set "UMSG=This folder is not a Git checkout." & goto :upd_fail

set "DIRTY="
for /f "delims=" %%L in ('git status --porcelain --untracked-files=no 2^>nul') do set "DIRTY=1"
if defined DIRTY git status --short --untracked-files=no
if defined DIRTY set "UMSG=You have local changes to tracked files. Commit or stash them (git stash), then retry." & goto :upd_fail

set "TRACKED="
for /f "delims=" %%L in ('git ls-files -- .env accounts data Userbot/accounts Userbot/data Userbot/.env 2^>nul') do set "TRACKED=%%L"
if defined TRACKED set "UMSG=User data is tracked by Git: %TRACKED%" & goto :upd_fail

set "BRANCH="
for /f "delims=" %%B in ('git symbolic-ref --quiet --short HEAD 2^>nul') do set "BRANCH=%%B"
if not defined BRANCH set "UMSG=Detached HEAD: check out your branch first." & goto :upd_fail
set "OLDSHA="
for /f "delims=" %%S in ('git rev-parse HEAD') do set "OLDSHA=%%S"

echo  Fetching origin/%BRANCH% ...
git fetch --quiet --prune --no-tags origin "+refs/heads/%BRANCH%:refs/remotes/origin/%BRANCH%"
if errorlevel 1 set "UMSG=git fetch failed. Check your network connection." & goto :upd_fail

set "AHEAD=0"
set "BEHIND=0"
for /f "tokens=1,2" %%A in ('git rev-list --left-right --count HEAD...origin/%BRANCH% 2^>nul') do (
    set "AHEAD=%%A"
    set "BEHIND=%%B"
)

if defined CLI_CHECK goto :upd_check
if not "%AHEAD%"=="0" set "UMSG=Local-only commits exist on %BRANCH%. Push them first (git push), then retry." & goto :upd_fail
if "%BEHIND%"=="0" echo  Code is already up to date.
if "%BEHIND%"=="0" goto :upd_deps

set "BAD="
for /f "delims=" %%L in ('git ls-tree -r --name-only origin/%BRANCH% -- .env accounts data Userbot/accounts Userbot/data Userbot/.env 2^>nul') do set "BAD=%%L"
if defined BAD set "UMSG=The remote branch tracks protected user data: %BAD%" & goto :upd_fail

call :backup_data
if errorlevel 1 goto :upd_fail

echo  Applying %BEHIND% commit(s) ...
git merge --ff-only --quiet origin/%BRANCH%
if errorlevel 1 set "UMSG=Fast-forward failed. Nothing was reset." & goto :upd_fail
set "MERGED=1"
>".git\teleweave_prev_sha" echo %OLDSHA%

:upd_deps
call :sync_deps
if errorlevel 1 goto :upd_rollback
if not defined MERGED goto :upd_ok
call :syntax_check
if errorlevel 1 goto :upd_rollback

:upd_ok
set "NEWV=unknown"
if exist VERSION set /p NEWV=<VERSION
echo.
echo  ----------------------------------------------
echo   Version: %APP_VERSION% -^> %NEWV%
echo  ----------------------------------------------
if defined MERGED git log --oneline --no-merges -n 12 %OLDSHA%..HEAD
echo.
echo  [ OK ] Update completed.
set "APP_VERSION=%NEWV%"
set "RC=0"
goto :finish

:upd_check
if "%BEHIND%"=="0" echo  [ OK ] Already up to date.
if not "%BEHIND%"=="0" echo  %BEHIND% new commit(s) on origin/%BRANCH%:
if not "%BEHIND%"=="0" git log --oneline --no-merges -n 15 HEAD..origin/%BRANCH%
if not "%AHEAD%"=="0" echo  [WARN] You also have %AHEAD% local-only commit(s).
set "RC=0"
goto :finish

:upd_rollback
if not defined MERGED goto :upd_fail
echo  [WARN] Update failed - restoring the previous version ...
git reset --keep %OLDSHA% >nul 2>nul
if errorlevel 1 (echo  [WARN] Automatic rollback failed. Run: git reset --keep %OLDSHA%) else (echo  [ OK ] Previous version restored. Your data was not touched.)
goto :upd_fail

:upd_fail
echo.
echo  [ERROR] %UMSG%
set "RC=1"
goto :finish

rem ---- backup accounts\data\.env before changing code (needs tar.exe) ----
:backup_data
where tar >nul 2>nul
if errorlevel 1 echo  [WARN] tar.exe not found - skipping the data backup. & exit /b 0
set "BKLIST="
for %%P in (.env accounts data Userbot\accounts Userbot\data Userbot\.env) do if exist "%%P" call set "BKLIST=%%BKLIST%% %%P"
if not defined BKLIST exit /b 0
set "BKDIR=%USERPROFILE%\.teleweave\backups"
if not exist "%BKDIR%" mkdir "%BKDIR%"
set "TS=backup"
for /f %%T in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd-HHmmss"') do set "TS=%%T"
tar -czf "%BKDIR%\teleweave-data-%TS%.tar.gz" %BKLIST%
if errorlevel 1 set "UMSG=Could not back up accounts/data/.env. Update aborted." & exit /b 1
echo  [ OK ] Data backup: %BKDIR%\teleweave-data-%TS%.tar.gz
powershell -NoProfile -Command "Get-ChildItem -LiteralPath '%BKDIR%' -Filter 'teleweave-data-*.tar.gz' | Sort-Object LastWriteTime -Descending | Select-Object -Skip 5 | Remove-Item -Force" >nul 2>nul
exit /b 0

rem ---- install packages only when requirements.txt (or Python) changed ----
:sync_deps
if not exist requirements.txt exit /b 0
set "WANT="
for /f "delims=" %%H in ('powershell -NoProfile -Command "(Get-FileHash -Algorithm SHA256 requirements.txt).Hash"') do set "WANT=%%H"
set "PYV=0"
for /f "delims=" %%V in ('%PY% -c "import sys; print(sys.version_info[0]*100+sys.version_info[1])"') do set "PYV=%%V"
set "WANT=%WANT%-py%PYV%"
set "HAVE="
if exist ".git\teleweave_deps" set /p HAVE=<".git\teleweave_deps"
if "%WANT%"=="%HAVE%" if not defined FORCEDEPS echo  Dependencies unchanged - pip skipped. & exit /b 0
echo  Installing dependencies ...
%PY% -m pip install --disable-pip-version-check --no-input --prefer-binary -r requirements.txt
if errorlevel 1 set "UMSG=Dependency installation failed." & exit /b 1
%PY% -m pip check
if errorlevel 1 set "UMSG=pip check found incompatible packages." & exit /b 1
>".git\teleweave_deps" echo %WANT%
echo  [ OK ] Dependencies installed.
exit /b 0

rem ---- parse every project .py file; nothing is imported or executed ----
:syntax_check
%PY% -m compileall -q main.py add_account.py settings.py Userbot
if errorlevel 1 set "UMSG=Python syntax check failed (see errors above)." & exit /b 1
echo  [ OK ] Python syntax check passed.
exit /b 0

rem ================================================================
rem  Reinstall: rebuild .venv (if you use one) and force-reinstall packages.
rem  No Git operations; accounts\ data\ .env are untouched.
rem ================================================================
:reinstall
echo.
echo  -- Reinstalling the Python environment --
echo.
if not exist ".venv\Scripts\python.exe" goto :reinstall_deps
if not defined SYSPY set "UMSG=A system Python is needed to rebuild .venv." & goto :upd_fail
echo  Rebuilding .venv ...
rmdir /s /q ".venv"
%SYSPY% -m venv .venv
if errorlevel 1 set "UMSG=Could not create .venv." & goto :upd_fail
set "PY=.venv\Scripts\python.exe"
%PY% -m pip install --disable-pip-version-check --no-input -q --upgrade pip
:reinstall_deps
set "FORCEDEPS=1"
call :sync_deps
if errorlevel 1 goto :upd_fail
echo.
echo  [ OK ] Reinstall completed.
set "RC=0"
goto :finish

rem ================================================================
rem  Locate a suitable Python (3.11+): .venv first, then python, then py -3
rem ================================================================
:find_python
set "PY="
set "SYSPY="
python -c "import sys" >nul 2>nul
if not errorlevel 1 set "SYSPY=python"
if not defined SYSPY py -3 -c "import sys" >nul 2>nul
if not defined SYSPY if not errorlevel 1 set "SYSPY=py -3"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY set "PY=%SYSPY%"
if not defined PY goto :find_python_missing
%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
if errorlevel 1 goto :find_python_old
exit /b 0
:find_python_missing
echo [ERROR] Python not found in PATH. Install Python 3.11+ first (python.org).
exit /b 1
:find_python_old
echo [ERROR] Python 3.11 or newer is required.
exit /b 1

rem ================================================================
:version
echo TeleWeave/Userbot version %APP_VERSION%
if defined CLI exit /b 0
pause
goto :menu

:help
echo  ==============================================================
echo           TELEWEAVE/USERBOT  -  COMMAND REFERENCE  (v%APP_VERSION%)
echo  ==============================================================
echo.
echo  Usage: run.bat [command] [args...]
echo.
echo  Commands:
echo    run                    Start the userbot (main.py)
echo    add                    Manage accounts
echo    settings [cmd]         Connection settings menu, or one subcommand
echo    update [--check]       Safe update (fast-forward only); --check only reports
echo    reinstall              Rebuild .venv (if present) and reinstall packages
echo    version                Show version
echo    help                   Show this help
echo.
echo  Settings subcommands (run.bat settings ^<cmd^>):
echo    show                   Print current connection settings
echo    set-direct             Switch to direct connection (no proxy)
echo    set-socks5 [host port [user] [pass]]
echo                           Switch to SOCKS5 proxy (prompts if args omitted)
echo    set-cf-no-worker       CF mode via Telegram's official endpoints
echo    set-cf-worker [domain] CF mode via personal relay Worker (prompts if omitted)
echo    test                   Live connection test of the active route
echo.
echo  Notes:
echo    * With arguments, run.bat returns the task's exit code and shows no menu
echo    * Ctrl+C during a running task returns to the launching menu
echo    * Connection mode is system-wide (applies to bot + account manager)
echo    * accounts\, data\ and the .env file are never touched by update/reinstall
echo.
if defined CLI exit /b 0
pause
goto :menu

:quit
endlocal
exit /b 0
