# Changelog

## v1.7.0 (2026-12-04)
- **Single-Page Home + Unified Settings**: Removed the left sidebar completely and placed a compact frosted top bar (`iCloud Downloader` logo, live status pill, Sleep Guard, Account pill, Theme selector, and **Settings** button `⌘,`).
- **Consolidated Settings View (`#tab-settings`)**: Moved **Storage**, **Filters & Rules**, **Verify & Reports**, **Gallery & Space Saver**, **Auto-Backup**, and **iCloud Account** into clean macOS Segmented Control panes inside the **Settings** view (`← Home` to return).
- **Equal-Height Cards & Native Menu Fix**: Equalized card heights across `.two-col`, `.drives-grid`, `.kpi-grid`, and `.audit-kpis` rows, and implemented `validateMenuItem:` / explicit item enabling in `app_window.js` so `iCloud Downloader -> Settings… ⌘,` is enabled and clickable in the macOS menu bar.

## v1.6.0 (2026-12-04)
- **Renamed App to iCloud Downloader + Apple System App Icon**: Renamed the macOS bundle (`iCloud Downloader.app`), window title, sidebar header, notifications, and metadata to **iCloud Downloader**, and crafted a crisp Apple-system-vibe gradient cloud + downward transfer glyph icon in `make_icon.py` and the sidebar SVG.
- **Redesigned Home Dashboard**:
  - Renamed **Live Backup Telemetry** → **Home** and left sidebar **Live Backup** → **Home** with a clean Home vector icon.
  - Removed the header downloading status line and moved **Current File Transferring** directly below the **Progress Ring Summary**, displaying `Downloading (xxxx/yyyyy)` cleanly inside it.
  - Added **Edit / Drag-and-Drop / Done** layout reordering (`#btnEditLayout`, persisted via `dashboard_order`) for both top-level Home blocks and individual KPI telemetry cards.

## v1.5.0 (2026-12-04)
- **Unblocked Fast CloudKit Metadata Scan + Honest Exact Totals**: Decoupled `_run_streaming_backup`'s CloudKit scanner from slow external USB disk writes (`all_tasks` + batch `410 Gone` refresh every 160 items) so scanning finishes as fast as CloudKit allows instead of staying blocked for hours behind downloads.
- **No More Fake Guesses During Scan**: While `streaming_scan_active` is `true`, the UI displays real scan progress (`SCANNING` ring %, `scanned / library_total` count, `+ (scanning…)` on bytes) and `scan_eta_seconds` (`Exact ETA in ~Xs`). The instant scanning finishes, **Complete %**, **Total Data Size**, and **Estimated Left** switch to 100% exact figures counting down 1 second at a time.

## v1.4.4 (2026-12-04)
- **Live 1-Second ETA Countdown & Scan-Phase Estimation**: Reworked `_compute_eta_seconds` in `telemetry.py` to count down smoothly 1 second at a time between 10-second model re-anchors (clamped to ±4% during scanning and ±20% when scan finishes), wait for at least 150 scanned items before locking initial streaming ETA, estimate scan-only ETA when skipped items dominate, and display exact remaining seconds (`#kpiEtaSec`) below `HH:MM:SS` in **Live Backup**.

## v1.4.3 (2026-12-04)
- **Instant Checkpoint Resume (`scan_checkpoints`)**: Eliminated the 20–30 minute CloudKit re-scan delay after stopping, restarting, or upgrading the app. `_run_streaming_backup` now persists contiguous progress (`lib_idx`, `next_offset`, `lib_counts`) in SQLite and resumes directly at the saved CloudKit `startRank` offset (with a 100-item safety overlap). Completed backups also fast-jump near the tail (`ASCENDING` assetDate order) to pick up newly added photos in seconds.
- **Checkpoint Reset**: Added `POST /api/backup/reset-checkpoint` and a **Reset Checkpoint (Full Rescan)** button in **Filters & Organization**.

## v1.4.2 (2026-12-04)
- **Apple HIG Native macOS Polish**: Added window frame autosave (`ICloudVaultMainWindow`), transparent unified titlebar, standard macOS `File` (`Choose Destination…` `⌘O`, `Close Window` `⌘W`), `Window` (`Minimize` `⌘M`, `Zoom`), and `Settings…` (`⌘,`) menus in `app_window.js`.
- **Translucent Functional Layer & Accessibility**: Added translucent sidebar/toast/modal surfaces with `prefers-reduced-transparency` and `prefers-reduced-motion` fallbacks, fixed Light Mode error alert contrast (`#991b1b`), added `:focus-visible` keyboard rings, made drive/gallery cards keyboard-activatable, and added `Escape` / `ArrowLeft` / `ArrowRight` navigation in the Gallery lightbox.
- **Installed Skills**: Added `apple-design`, `frontend-design`, and `webapp-testing` skills under `.agents/skills/`.

## v1.4.1 (2026-12-04)
- **Automatic Device Type & Speed Detection (`auto_tune_drive`)**: Automatically classifies plugged-in internal and external drives (`Internal SSD`, `External SSD`, `External USB HDD`, `External Slow USB / SD`, `Network Share`) via `diskutil` hardware metadata (`BusProtocol`, `SolidState`, `ParentWholeDisk`) plus a fast 8 MB sequential speed probe, and selects the optimal parallel stream count (`2` / `4` / `6` / `8`).
- **Auto-Tune UI & API**: Added `POST /api/storage/auto-tune`, automatic tuning when switching destination drives or starting a backup, an **Auto-Detect Drive Type & Speed** toggle with live status badge, and per-drive hardware/recommended-stream pills in **Drives & Storage**.

## v1.4.0 (2026-12-04)
- **Streaming Producer-Consumer Backup (`Start Backup`)**: Downloads now start in `<1 second` concurrently with CloudKit scanning via a bounded backpressure queue (`icv-scan` -> `ThreadPoolExecutor`), eliminating the 10–15 minute pre-scan delay on 50k+ libraries and preventing CloudKit URL expiration during downloads.
- **Per-Directory `os.scandir` Cache**: Replaced ~55k per-file `stat`/`isfile` USB syscalls during scan and pre-flight with in-memory per-folder `os.scandir` caching.
- **USB HDD Write Optimization**: Increased file write buffering to `1 MB` (`buffering=1048576`) and tuned default `download_concurrency` to `4 Parallel Streams (Recommended USB HDD)` (`1`/`2`/`4`/`6`/`8`/`12` selectable) to avoid mechanical SMR USB HDD head thrashing.
- **Subprocess Telemetry Fix**: Added 60-second TTL cache around `_diskutil_info()` in `storage.py` so 900ms `/api/telemetry` polling no longer spawns `/usr/sbin/diskutil info -plist` against external drives every second.

## v1.3.2 (2026-12-04)
- Lowered macOS window `minSize` from `980x640` to `480x480` in `app_window.js` so macOS Window Tiling / half-screen snapping works on all MacBook and external displays.
- Updated responsive CSS (`styles.css`) for half-screen (`<= 860px`) layout without hiding the sidebar toggle.

## v1.3.1 (2026-12-04)
- Moved **Saved Profiles** to the top of the Account page when signed in, collapsed the Sign-In form automatically once authenticated, and added an **Add Profile** button (`+ Add Profile`) to sign in additional Apple ID accounts.

## v1.3.0 (2026-12-04)
- **Up to 10x faster backup & scanning**: Added concurrent multi-stream downloads (`ThreadPoolExecutor`, 8 parallel streams by default, configurable 1–12), thread-local pooled HTTP keep-alive sessions bypassing `PyiCloudSession` per-file disk rewrites, 256 KB stream buffers, lock-guarded `410 Gone` refreshes, and bulk SQLite batch upserts (`WAL` + `synchronous=NORMAL`).
- **Customizable Live Backup View**: Added "Customize View" panel to toggle individual Live Backup cards/widgets and adjust parallel stream concurrency.
- **Collapsible Menu Bar**: Added hide/show toggle button on the left sidebar (`sidebar_collapsed` persisted).
- **Professional Vector Icon Pack**: Replaced all emojis across the UI with clean Lucide-style inline SVG vector icons.
- **Account Menu Simplification**: Removed the iCloud Account nav link from the left sidebar (accessible via the reactive top-right and bottom-left Sign-In buttons) and removed the green `AES-256-GCM` badge next to `iCloud Account`.

## v1.2.4 (2026-12-04)
- Fixed ETA still jumping after long scans: excluded `scanning` time from download throughput average (`_dl_elapsed_s`), added a 120-second sliding byte-rate window (`_eta_window`) including inter-file pauses, and clamped ETA updates to a 15-second cadence with max ±5% change per update.

## v1.2.3 (2026-12-04)
- Stabilized Estimated Remaining Time (ETA) in `TelemetryTracker`: blended 30s slow EWMA with cumulative session throughput, quantized intervals (`5s`/`30s`/`60s`), and 5-second damped refresh cadence so ETA remains accurate without fluctuating every second.

## v1.2.2 (2026-12-04)
- Added **All Libraries (Personal + Shared)** (`__ALL__`) scope and set it as default so Shared Photo Library items are included alongside `PrimarySync` (resolving 30k vs 50k+ discrepancy when Shared Library is active).
- Added per-library item counts in `list_libraries_and_albums`, per-library breakdown logging during scans, and automatic warning when `PrimarySync` is selected while a Shared Library has additional items.

## v1.2.1 (2026-12-04)
- Fixed `Gone (410)` batch failures during long backups: Apple CloudKit `downloadURL` tokens expire after ~15 minutes. Added proactive 10-minute batch URL refresh (`_refresh_upcoming_urls`) and automatic reactive refresh on HTTP `410 Gone` without 12s wasted retry sleeps.

## v1.2.0 (2026-12-04)
- Added reactive top-right and bottom-left Sign-In status buttons across the app that navigate directly to the iCloud Sign-In page.
- Simplified the Sign-In page to show only Profile Name, Email, and Password, with the 2FA verification card strictly hidden unless Apple requires 2FA/2SA.
- Encrypted account identifiers (`apple_id`, `label`) in SQLite and iCloud session/cookie files at rest using AES-256-GCM (`libcrypto` AEAD) with a 256-bit master key stored in macOS Keychain (`0700`/`0600` vault permissions + plaintext shredding).
- Hardened local API server with `HttpOnly; SameSite=Strict` session cookies, Content-Security-Policy, Host/Origin DNS-rebinding & CSRF checks, auth brute-force rate limiting, and stripped internal `cookie_dir` paths from API JSON.

## v1.1.2 (2026-12-04)
- Fixed `list index out of range` during 2FA verification and SMS code dispatch: `pyicloud_ipd` sets both `requires_2fa` and `requires_2sa` to `True` for HSA2 accounts, so `verify_mfa_code` and `send_mfa_sms` now check `requires_2fa` before `requires_2sa` and guard `trusted_devices` indexing.
- Tracked selected SMS device ID in UI when verifying SMS-delivered 2FA codes.

## v1.1.1 (2026-12-04)
- Fixed JXA `-[NSNull count]` exception on launch by passing `$()` (`nil`) instead of JS `null` to Objective-C `NSFileManager` / `NSString` APIs.
- Fixed JXA nil-wrapper truthiness check (`isPresent`) and `$.NSApplication.sharedApplication` references in `app_window.js`.

## v1.1 (2026-12-04)
- Switched `.app` launcher from shell script + `osascript` to a native universal (`arm64` + `x86_64`) Mach-O stay-open Cocoa applet built via `osacompile -l JavaScript -s` and ad-hoc signed with `codesign`, fixing Dock icon bouncing on launch.
- Added `--port 0 --port-file` dynamic port handoff in `backend.server` and `NSTask` process supervision in `app_window.js` with fallback error alerts and `~/Library/Logs/iCloudVault/app_backend.log` logging.
- Updated `CFBundleShortVersionString` to `1.1.0` (`CFBundleVersion` `2`) and verified bundle signature & tests.

## v1.0 (2026-12-04)
- Initial release of iCloud Vault macOS app with `icloudpd` (`1.35.0`) / `pyicloud_ipd` backend, native `WKWebView` GUI, live progress %, network & drive speed telemetry, drive usage %, elapsed/ETA timers, internal/external drive selection, Pre-Flight dry-run scan, incremental `.part` resume, SHA-256 verification & CSV/JSON reports, in-app gallery & dry-run Space Saver, multi-account 2FA/Keychain support, and `LaunchAgent` auto-backup.
