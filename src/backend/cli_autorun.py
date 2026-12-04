"""Headless auto-backup runner invoked by macOS LaunchAgent on schedule or drive plug-in."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from .backup_engine import BackupEngine
from .scheduler import send_macos_notification
from .state_db import StateDB, get_app_support_dir
from .storage import inspect_storage_path
from .telemetry import TelemetryTracker


def main() -> int:
    db = StateDB()
    settings = db.get_settings()
    if not settings.get("automation_enabled"):
        return 0

    target_dir = os.path.expanduser(settings["target_dir"])
    storage = inspect_storage_path(target_dir)

    # Debounce rapid /Volumes notifications & verify target drive is present
    if settings.get("automation_on_mount"):
        expected_uuid = settings.get("automation_mount_uuid") or ""
        expected_name = settings.get("automation_mount_name") or ""
        if not storage["is_mounted"]:
            print(f"[AutoBackup] Skipping: target drive {target_dir} is not mounted.")
            return 0
        if expected_uuid and storage.get("volume_uuid") and storage["volume_uuid"] != expected_uuid:
            print(f"[AutoBackup] Skipping: mounted drive UUID does not match {expected_name}.")
            return 0

    lock_file = get_app_support_dir() / "autobackup.lock"
    if lock_file.exists() and time.time() - lock_file.stat().st_mtime < 3600:
        print("[AutoBackup] Skipping: another auto-backup run is active.")
        return 0
    lock_file.write_text(str(os.getpid()))

    telemetry = TelemetryTracker()
    telemetry.start_sampler()
    engine = BackupEngine(db, telemetry)

    try:
        acct = db.get_active_account()
        if not acct:
            print("[AutoBackup] No configured iCloud account.")
            return 1

        auth = engine.authenticate_account(
            apple_id=acct["apple_id"],
            password=None,
            domain=acct["domain"],
            adp_web_access=bool(acct["adp_web_access"]),
            save_in_keychain=bool(acct["save_in_keychain"]),
            label=acct["label"],
            bandwidth_limit_mbps=acct["bandwidth_limit_mbps"],
            default_library=acct["default_library"],
        )
        if not auth.get("authenticated"):
            send_macos_notification(
                "iCloud Downloader Backup Needs Sign-In",
                f"Open iCloud Downloader to renew 2FA for {acct['apple_id']}.",
            )
            print(f"[AutoBackup] Auth/2FA required: {auth.get('error', '2FA needed')}")
            return 2

        engine.start_backup(account_id=acct["id"])
        while engine.is_busy():
            time.sleep(1.0)

        snap = telemetry.snapshot()
        if snap["state"] == "completed":
            send_macos_notification(
                "iCloud Downloader Complete",
                f"Saved {snap['downloaded_items']} new items ({snap['skipped_items']} skipped) to {storage['volume_name']}.",
            )
            return 0
        else:
            send_macos_notification(
                "iCloud Downloader Backup Issue",
                snap.get("error_message") or snap.get("phase_detail") or "Check logs in iCloud Downloader.",
            )
            return 1
    finally:
        telemetry.stop_sampler()
        try:
            lock_file.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
