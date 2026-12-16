Open Notebook - Portable Desktop Edition
=========================================

A native desktop window (powered by the system WebView2 runtime) - no browser,
no tabs, no address bar. Closing the window stops all background services.

RUN
---
Double-click "OpenNotebook.exe".
  - No console window, no command prompt flash.
  - The Open Notebook window appears after services start:
    SurrealDB -> API (first run runs DB migrations) -> background worker -> Next.js.
  - In Task Manager the Python processes appear as "OpenNotebook.exe".
  - Close the window to shut everything down. Nothing keeps running.
  - Single instance: launching again while it is running just brings the
    existing window to the foreground (a second window is not opened).
  - Service logs rotate automatically, capped at ~1 MB each plus one .old.

DESKTOP / START-MENU SHORTCUT
-----------------------------
Run "创建桌面快捷方式.bat" once. It creates an "Open Notebook" shortcut on
the Desktop and in the Start Menu (icon embedded, points at OpenNotebook.exe);
you can then pin it to the taskbar. Re-run it if you move this folder.

REQUIREMENT
-----------
Windows 10/11 with the WebView2 runtime. It is preinstalled on Windows 11 and
on nearly all up-to-date Windows 10 systems. If a window reports WebView2 is
missing, install the Evergreen runtime once from:
  https://developer.microsoft.com/microsoft-edge/webview2/

CONFIGURE
---------
- Copy ".env.example" to ".env" and edit:
  - OPEN_NOTEBOOK_ENCRYPTION_KEY  (recommended: your own secret)
  - OPEN_NOTEBOOK_PASSWORD        (optional password protection)
- A local Chinese embedding model (bge-small-zh-v1.5) is bundled.
  It is selected automatically if no default or existing vectors are present.
  Chat and summaries still need a language model.
- AI provider keys are configured inside the app: Manage -> Models

FOLDERS
-------
- OpenNotebook.exe   launcher (15 KB; starts the bundled Python host)
- runtime\           Python host (runtime\python\OpenNotebook.exe),
                      SurrealDB, ffmpeg, Node.js (runtime\node),
                      frontend (runtime\frontend, updater-managed),
                      pywebview (do not modify)
- models\            Offline embeddings and tokenizer (keep this folder)
- app\               application code + desktop_app.py launcher
                      updater.py = the in-app updater (do not modify)
- web\               Legacy static files, unused by the current UI.
- data\              ALL your data: database, uploads, podcasts, window
                      profile, logs, downloaded updates, update backups.
                      Back up this folder to back up everything.
                      Troubleshooting logs: data\logs\

UPDATES (in-app)
----------------
On startup the app checks the upstream repository (default: at most once a
day) and offers the new version in the loading window. Accepting it will
download the source, sync Python dependencies (pinned to the upstream
uv.lock) and rebuild the frontend with the bundled Node.js - a few minutes
on first run. The update is applied immediately after staging and the app
starts on the new version; if a service then fails its health check, the
previous version is restored automatically. Back up data\ and .env before upgrading. Code rollback
does not reverse database migrations.

- Update channel: .env  OPEN_NOTEBOOK_UPDATE_CHANNEL=release (default) | main
- Check frequency: .env  OPEN_NOTEBOOK_UPDATE_CHECK=daily (default) | always | off
- Mirrors for slow networks: NPM_REGISTRY / PIP_INDEX_URL (see .env.example)
- Current version: app\version.txt
- Manual CLI (close the app first):
    runtime\python\python.exe app\updater.py status|check|stage|apply|rollback
- Update history and backups: data\update\ (updater.log, backup-*)

PORTABILITY
-----------
No registry writes, no installed services, no browser dependency. Move or copy
the whole folder anywhere (including a USB drive). Delete the folder to
uninstall. (Re-run the shortcut script after moving, if you use shortcuts.)

IF THE WINDOW FAILS TO APPEAR
-----------------------------
Check data\logs\ (surreal.log / api.log / worker.log).
"Stop OpenNotebook.bat" force-kills any leftover processes.

PORTS (localhost only, active while the window is open)
--------------------------------------------------------
- 8502  Next.js UI
- 5055  API
- 8000  SurrealDB
