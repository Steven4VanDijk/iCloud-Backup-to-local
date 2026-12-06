# iCloud Downloader — Conversation & Project Handoff

## Repository & Environment
- **Repo:** `https://github.com/Steven4VanDijk/iCloud-Backup-to-local.git` (`main`)
- **Version:** `1.7.0` (app bundle: `iCloud Downloader.app`, `com.local.iclouddownloader`)
- **Python runtime:** `/opt/homebrew/opt/icloudpd/libexec/bin/python`
- **Build `.app` bundle (macOS):**
  ```bash
  ./build_app.sh
  ```
- **Run unit tests:**
  ```bash
  /opt/homebrew/opt/icloudpd/libexec/bin/python -m unittest -v tests/test_icloud_vault.py
  ```

## Architecture & Recent Changes
- **Native Cocoa / WKWebView wrapper (`src/native/app_window.js`):**
  - Stay-open `osacompile -l JavaScript` macOS app launching local Flask + Waitress (`src/backend/server.py`).
  - Menu bar `Settings…` (`⌘,`) and `File → Choose Destination…` (`⌘O`), plus folder/save dialogs, use `dispatchNativeUiEvent(...)` (`NSTask` `/usr/bin/curl` → `POST /api/native/ui-event`) instead of `WKWebView.evaluateJavaScriptCompletionHandler` (which crashed on macOS 15 with `JSOCForwardInvocation`).
- **Frontend (`src/ui/index.html`, `src/ui/styles.css`, `src/ui/app.js`):**
  - Single-page **Home** layout with editable/rearrangeable equal-height widgets and unified **Settings** (`#tab-settings` with segmented panes).
  - Receives native menu/dialog events via `pollNativeEventsLoop()` (`GET /api/native/ui-events?wait=2.5`) and `pollTelemetry()` (`GET /api/telemetry`).
- **Backend & Storage (`src/backend/`):**
  - `state_db.py`: Per-user data directory `~/Library/Application Support/iCloudVault` (`get_app_support_dir()`).
  - `backup_engine.py`: Streaming CloudKit page scan + parallel download workers, EXIF/XMP support, drive speed benchmarking & auto-tuning.
  - `gallery_and_cleaner.py`: Local backed-up gallery + dry-run-guarded Space Saver (moves verified backed-up items from iCloud to iCloud Recently Deleted; never deletes local files).
  - `scheduler.py` / `cli_autorun.py`: Optional macOS LaunchAgent (`com.local.icloudvault.autobackup`) for scheduled or drive-mount backups.

## Important Behavior Notes & Open Item
1. **Deleting photos on iPhone:** Local backed-up files on your Mac / external drive are **never** deleted by backup runs (one-way backup).
2. **Backing up new photos (known bug to fix next):**
   - `pyicloud_ipd` returns iCloud photos **newest first** (`offset 0` = newest), but `backup_engine.py` (`_run_streaming_backup`) currently computes completed-checkpoint resume offsets from the tail (`min(cur_c, prev_c) - 100`), which skips newly added photos at `offset 0` when `recent_limit == 0` and `until_found == 0`.
   - **Current workaround:** Set **Stop After N Existing (`until_found`)** in **Settings → Filters** to e.g. `50` (or click **Reset Checkpoint (Full Rescan)**).
   - **Next recommended code task:** Update `_run_streaming_backup` in `src/backend/backup_engine.py` so completed runs resume from `offset 0` (newest first) and interrupted runs also check newly added head items.
