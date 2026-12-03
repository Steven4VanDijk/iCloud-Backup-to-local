"""macOS LaunchAgent automation (scheduled & external-drive mount trigger) + notifications."""

from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path
from typing import Any, Dict

from .state_db import StateDB, get_app_support_dir


AGENT_LABEL = "com.local.icloudvault.autobackup"
ICLOUDPD_PYTHON = "/opt/homebrew/opt/icloudpd/libexec/bin/python"


def send_macos_notification(title: str, message: str) -> None:
    """Display a native macOS notification banner."""
    safe_title = title.replace('"', "'")
    safe_msg = message.replace('"', "'")
    try:
        subprocess.run(
            [
                "/usr/bin/osascript",
                "-e",
                f'display notification "{safe_msg}" with title "{safe_title}"',
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def get_launch_agent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"


def get_automation_log_path(create_dir: bool = False) -> Path:
    override = os.environ.get("ICLOUD_VAULT_DATA_DIR")
    log_dir = (Path(override) / "logs") if override else (Path.home() / "Library" / "Logs" / "iCloudVault")
    if create_dir:
        log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / "autobackup.log"


def get_automation_status(db: StateDB) -> Dict[str, Any]:
    settings = db.get_settings()
    plist_path = get_launch_agent_path()
    log_path = get_automation_log_path(create_dir=False)
    recent_log = ""
    if log_path.is_file():
        try:
            recent_log = "\n".join(log_path.read_text(errors="replace").splitlines()[-40:])
        except OSError:
            pass
    return {
        "enabled": bool(settings.get("automation_enabled", False)),
        "on_mount": bool(settings.get("automation_on_mount", False)),
        "mount_uuid": settings.get("automation_mount_uuid", ""),
        "mount_name": settings.get("automation_mount_name", ""),
        "schedule": settings.get("automation_schedule", "daily"),
        "hour": int(settings.get("automation_hour", 2)),
        "minute": int(settings.get("automation_minute", 0)),
        "plist_exists": plist_path.is_file(),
        "plist_path": str(plist_path),
        "log_path": str(log_path),
        "recent_log": recent_log,
    }


def apply_automation_settings(db: StateDB, payload: Dict[str, Any], src_root: Path) -> Dict[str, Any]:
    """Persist automation config and install/remove the macOS LaunchAgent plist."""
    updates = {
        "automation_enabled": bool(payload.get("enabled", False)),
        "automation_on_mount": bool(payload.get("on_mount", False)),
        "automation_mount_uuid": str(payload.get("mount_uuid", "")),
        "automation_mount_name": str(payload.get("mount_name", "")),
        "automation_schedule": str(payload.get("schedule", "daily")),
        "automation_hour": max(0, min(23, int(payload.get("hour", 2)))),
        "automation_minute": max(0, min(59, int(payload.get("minute", 0)))),
    }
    settings = db.update_settings(updates)
    plist_path = get_launch_agent_path()
    uid = os.getuid()

    # Unload any existing agent first
    if plist_path.is_file():
        subprocess.run(
            ["/bin/launchctl", "bootout", f"gui/{uid}", str(plist_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )

    if not settings["automation_enabled"]:
        if plist_path.is_file():
            plist_path.unlink()
        return get_automation_status(db)

    plist_path.parent.mkdir(parents=True, exist_ok=True)
    log_path = get_automation_log_path(create_dir=True)
    py_exe = ICLOUDPD_PYTHON if os.path.exists(ICLOUDPD_PYTHON) else "/opt/homebrew/bin/python3"

    plist_data: Dict[str, Any] = {
        "Label": AGENT_LABEL,
        "ProgramArguments": [py_exe, "-m", "backend.cli_autorun"],
        "WorkingDirectory": str(src_root),
        "EnvironmentVariables": {
            "PYTHONPATH": str(src_root),
            "ICLOUD_VAULT_DATA_DIR": str(get_app_support_dir()),
        },
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
        "RunAtLoad": False,
    }

    if settings["automation_on_mount"]:
        plist_data["WatchPaths"] = ["/Volumes"]

    sched = settings["automation_schedule"]
    hour = int(settings["automation_hour"])
    minute = int(settings["automation_minute"])
    if sched == "hourly":
        plist_data["StartCalendarInterval"] = {"Minute": minute}
    elif sched == "weekly":
        plist_data["StartCalendarInterval"] = {"Weekday": 0, "Hour": hour, "Minute": minute}
    elif sched == "daily":
        plist_data["StartCalendarInterval"] = {"Hour": hour, "Minute": minute}

    with open(plist_path, "wb") as f:
        plistlib.dump(plist_data, f)

    subprocess.run(
        ["/bin/launchctl", "bootstrap", f"gui/{uid}", str(plist_path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return get_automation_status(db)
