# iCloud Downloader

**iCloud Downloader** is a native macOS `.app` (`v1.7.0`) for backing up photos and videos directly from iCloud to internal or external storage drives, featuring real-time throughput telemetry, auto-tuned streaming multi-stream downloads, a single-page customizable **Home** dashboard with a unified **Settings** (`⌘,`) view, integrity verification, an in-app gallery, and `LaunchAgent` automation.

## Features

- **Native macOS Window (`AppKit` + `WKWebView`)**:
  - Resizable down to `480×480` for macOS half-screen / quarter-screen window snapping.
  - Native Finder destination picker (`NSOpenPanel`), native report export (`NSSavePanel`), and **Reveal in Finder**.
  - Collapsible left sidebar and customizable **Live Backup** dashboard cards (**Customize View**).
- **Streaming & High-Speed Parallel Downloads**:
  - Streaming Producer-Consumer backup starts downloading within `<1s` concurrently with iCloud scanning using bounded backpressure (eliminates long pre-scan waits and stale CloudKit URLs).
  - Multi-stream concurrent downloads (`ThreadPoolExecutor`, automatically tuned `2` / `4` / `6` / `8` streams by detected drive type & speed or configurable `1`–`12`), per-directory `os.scandir` scan caching, `1 MB` buffered disk writes, and `60s`-cached storage telemetry.
  - Pooled HTTP keep-alive sessions, 256 KB streaming chunks, `.part` HTTP `Range` resume, and automatic CloudKit `410 Gone` download URL refresh.
  - Bulk SQLite batching (`WAL` + `synchronous=NORMAL`).
- **Real-Time Telemetry**:
  - Item & byte-level **Progress %**, **Network Speed** (`MB/s`, `Mbps`, peak, system RX), **Drive Write Speed** (`MB/s` + 32 MB sequential Read/Write benchmark), **Drive Usage %**, **Already Used** time, **Estimated Remaining Time (ETA)** (120s sliding window excluding scan time), and a 120-second dual-series SVG throughput chart.
- **Library & Storage Support**:
  - **All Libraries (Personal + Shared)** (`__ALL__`), `PrimarySync`, Shared Libraries, and specific albums.
  - Internal & external `/Volumes/*` drive discovery with disconnect auto-pause protection (`check_mount_intact`) and Mac Sleep Guard (`caffeinate -dims`).
  - Folder templates (`{:%Y/%m/%d}`, `{:%Y/%m}`, `{:%Y}`, `{album}/{:%Y/%m}`, `none`), media filters (Photos, Videos, Live Photos, Screenshots, RAW+JPEG alignment), EXIF DateTime preservation, and `.xmp` sidecars.
- **Verification, Gallery, Space Saver & Automation**:
  - Size & SHA-256 integrity audit, failed-item retry, and CSV / JSON backup manifest export.
  - In-app photo/video gallery (`sips` / `ffmpeg` thumbnails + HTTP `206` video streaming).
  - Dry-run guarded **Safe iCloud Space Saver** (moves verified backed-up items to iCloud *Recently Deleted*).
  - macOS `LaunchAgent` auto-backup on schedule or when a designated external drive connects.
- **Security & Encryption**:
  - Passwords stored in **macOS Keychain** via `keyring` (never in SQLite or logs).
  - Account identifiers (`apple_id`, `label`) encrypted in `vault.db` and iCloud session/cookie files sealed at rest using **AES-256-GCM** (`libcrypto` AEAD) with a 256-bit master key in macOS Keychain (`0700`/`0600` permissions).
  - Local API bound to `127.0.0.1` with per-launch token, `HttpOnly; SameSite=Strict` session cookies, strict CSP, Host/Origin DNS-rebinding & CSRF checks, and auth brute-force rate limiting.

## Requirements

- macOS 13.0+ (tested on macOS 15.6.1)
- Homebrew `icloudpd` (`1.35.0` at `/opt/homebrew/opt/icloudpd/libexec/bin/python`)
- Optional: `ffmpeg` (for video thumbnails in the in-app gallery)

## Quick Start

1. Double-click `iCloud Downloader.app` (or drag it to `/Applications` first).
2. Click **Not Signed In · Sign In** (top-right or bottom-left) and sign in with your **Profile Name**, **Email**, and **Password** (enter the 6-digit 2FA code when prompted).
3. Choose your internal or external drive in **Drives & Storage** (or **Choose Storage…**).
4. Click **Pre-Flight Scan** to preview counts and free space, or click **Start Backup** directly to begin streaming downloads immediately.

## Building & Testing

```zsh
# Rebuild iCloud Downloader.app
./build_app.sh

# Run automated unit and integration tests
/opt/homebrew/opt/icloudpd/libexec/bin/python -m unittest -v tests/test_icloud_vault.py
```

## Project Structure

- `build_app.sh` — Packages `iCloud Downloader.app` via `osacompile -l JavaScript -s`, generates `AppIcon.icns`, updates `Info.plist`, and ad-hoc signs with `codesign`.
- `src/backend/` — Flask/Waitress API server (`server.py`), backup engine (`backup_engine.py`), AES-256-GCM vault (`crypto_vault.py`), SQLite store (`state_db.py`), storage & benchmark (`storage.py`), telemetry (`telemetry.py`), gallery/audit/cleaner (`gallery_and_cleaner.py`), and `LaunchAgent` scheduler (`scheduler.py`, `cli_autorun.py`).
- `src/native/` — Stay-open Cocoa + `WKWebView` macOS shell (`app_window.js`) and `.icns` generator (`make_icon.py`).
- `src/ui/` — Frontend SPA (`index.html`, `styles.css`, `app.js`).
- `tests/test_icloud_vault.py` — Automated test suite (15 tests).
