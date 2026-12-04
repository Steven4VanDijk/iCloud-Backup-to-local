"""macOS internal & external storage discovery, mount safety, usage %, and speed benchmark."""

from __future__ import annotations

import os
import plistlib
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


SKIP_VOLUME_NAMES = {"Preboot", "Recovery", "VM", "Update", "xART", "iSCPreboot", "Hardware"}
_DISKUTIL_CACHE_LOCK = threading.Lock()
_DISKUTIL_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_AUTO_TUNE_CACHE_LOCK = threading.Lock()
_AUTO_TUNE_CACHE: Dict[Tuple[str, int], Tuple[float, Dict[str, Any]]] = {}


def _diskutil_info(path: str) -> Dict[str, Any]:
    """Query macOS diskutil info -plist for a mount point with 60s cache to avoid USB polling."""
    now = time.monotonic()
    with _DISKUTIL_CACHE_LOCK:
        cached = _DISKUTIL_CACHE.get(path)
        if cached and (now - cached[0]) < 60.0:
            return cached[1]
    try:
        proc = subprocess.run(
            ["/usr/sbin/diskutil", "info", "-plist", path],
            capture_output=True,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            data = plistlib.loads(proc.stdout)
            if isinstance(data, dict):
                with _DISKUTIL_CACHE_LOCK:
                    _DISKUTIL_CACHE[path] = (now, data)
                return data
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException):
        pass
    return {}


def _statvfs_metrics(path: str) -> Tuple[int, int, int, float]:
    """Return (total_bytes, used_bytes, free_bytes, used_percent) via os.statvfs."""
    st = os.statvfs(path)
    total = int(st.f_blocks) * int(st.f_frsize)
    avail = int(st.f_bavail) * int(st.f_frsize)
    # Use f_bavail for non-root available capacity, consistent with macOS Finder/df
    used = max(0, total - int(st.f_bfree) * int(st.f_frsize))
    # On APFS snapshots/purgeable volumes, total_used = total - avail reflects real headroom
    effective_used = max(used, total - avail)
    used_pct = round((effective_used / total) * 100.0, 2) if total > 0 else 0.0
    return total, effective_used, avail, used_pct


def _existing_anchor(path: str) -> Path:
    """Walk up to the nearest existing ancestor directory."""
    cur = Path(os.path.expanduser(path)).resolve(strict=False)
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return cur


def _mount_point_for(path: Path) -> str:
    cur = path
    while cur != cur.parent:
        if os.path.ismount(str(cur)):
            return str(cur)
        cur = cur.parent
    return "/"


def inspect_storage_path(target_path: str) -> Dict[str, Any]:
    """Inspect capacity, usage %, mount point, device id, and writability for any target path."""
    expanded = os.path.expanduser(target_path or "~/Pictures/iCloud Vault")
    anchor = _existing_anchor(expanded)
    mount_point = _mount_point_for(anchor)

    total_b, used_b, free_b, used_pct = _statvfs_metrics(str(anchor))
    info = _diskutil_info(mount_point)
    volume_name = info.get("VolumeName") or ("Macintosh HD" if mount_point == "/" else Path(mount_point).name)
    is_internal = bool(info.get("Internal", mount_point == "/"))
    protocol = str(info.get("BusProtocol") or ("Apple Fabric" if is_internal else "External"))
    fs_type = str(info.get("FilesystemName") or info.get("FilesystemType") or "APFS")
    volume_uuid = str(info.get("VolumeUUID") or "")
    solid_state = _resolve_solid_state(info)
    profile = _classify_drive_profile(is_internal, protocol, solid_state)

    # On macOS, /Volumes/<Name> missing means external volume is disconnected
    volumes_prefix = "/Volumes/"
    expected_mounted = True
    if expanded.startswith(volumes_prefix):
        parts = Path(expanded).parts
        if len(parts) >= 3:
            vol_root = str(Path("/") / parts[1] / parts[2])
            expected_mounted = os.path.ismount(vol_root)

    try:
        st_dev = os.stat(mount_point).st_dev
    except OSError:
        st_dev = -1

    writable = os.access(str(anchor), os.W_OK)
    return {
        "target_path": expanded,
        "anchor_path": str(anchor),
        "mount_point": mount_point,
        "volume_name": volume_name,
        "volume_uuid": volume_uuid,
        "is_internal": is_internal,
        "protocol": protocol,
        "solid_state": solid_state,
        "device_type": profile["device_type"],
        "recommended_concurrency": profile["recommended_concurrency"],
        "filesystem": fs_type,
        "total_bytes": total_b,
        "used_bytes": used_b,
        "free_bytes": free_b,
        "used_percent": used_pct,
        "st_dev": st_dev,
        "is_mounted": expected_mounted,
        "writable": writable,
    }


def check_mount_intact(target_dir: str, expected_dev: int, expected_mount: str) -> Tuple[bool, str]:
    """Verify the target volume hasn't disconnected mid-backup (prevents ghost writes to /Volumes)."""
    if expected_mount and expected_mount != "/":
        if not os.path.ismount(expected_mount):
            return False, f"Storage volume unmounted: {expected_mount}"
        try:
            cur_dev = os.stat(expected_mount).st_dev
            if expected_dev > 0 and cur_dev != expected_dev:
                return False, f"Storage device changed for {expected_mount}"
        except OSError as exc:
            return False, f"Storage volume unreachable: {exc}"
    if target_dir.startswith("/Volumes/"):
        parts = Path(target_dir).parts
        if len(parts) >= 3:
            vol_root = str(Path("/") / parts[1] / parts[2])
            if not os.path.ismount(vol_root):
                return False, f"External drive {vol_root} is not mounted"
    return True, "ok"


def list_storage_drives() -> List[Dict[str, Any]]:
    """Return internal and external mounted macOS drives with usage %, capacity, and bus protocol."""
    candidates: List[str] = ["/"]
    seen_mounts = set()
    try:
        for entry in sorted(os.listdir("/Volumes")):
            if entry in SKIP_VOLUME_NAMES or entry.startswith("."):
                continue
            full = os.path.join("/Volumes", entry)
            if os.path.isdir(full):
                candidates.append(full)
    except OSError:
        # Fallback if /Volumes listing is restricted in a sandboxed environment
        pass

    drives: List[Dict[str, Any]] = []
    for cand in candidates:
        try:
            real_mount = _mount_point_for(Path(cand).resolve())
            if real_mount in seen_mounts:
                continue
            seen_mounts.add(real_mount)
            info = _diskutil_info(cand)
            if info.get("SystemImage") or info.get("MountPoint") in {"/System/Volumes/VM", "/System/Volumes/Preboot"}:
                continue
            total_b, used_b, free_b, used_pct = _statvfs_metrics(cand)
            if total_b <= 0:
                continue
            is_internal = bool(info.get("Internal", real_mount == "/"))
            protocol = str(info.get("BusProtocol") or ("Apple Fabric" if is_internal else "External"))
            solid_state = _resolve_solid_state(info)
            profile = _classify_drive_profile(is_internal, protocol, solid_state)
            vol_name = info.get("VolumeName") or ("Macintosh HD" if real_mount == "/" else os.path.basename(cand))
            suggested_backup_dir = (
                os.path.expanduser("~/Pictures/iCloud Vault")
                if real_mount == "/"
                else os.path.join(cand, "iCloud Vault")
            )
            drives.append(
                {
                    "mount_point": cand if cand != "/" else "/",
                    "volume_name": vol_name,
                    "volume_uuid": str(info.get("VolumeUUID") or ""),
                    "is_internal": is_internal,
                    "kind": "Internal" if is_internal else "External",
                    "protocol": protocol,
                    "solid_state": solid_state,
                    "device_type": profile["device_type"],
                    "recommended_concurrency": profile["recommended_concurrency"],
                    "media_type": str(info.get("MediaType") or "Generic"),
                    "filesystem": str(info.get("FilesystemName") or info.get("FilesystemType") or "APFS"),
                    "total_bytes": total_b,
                    "used_bytes": used_b,
                    "free_bytes": free_b,
                    "used_percent": used_pct,
                    "writable": os.access(cand, os.W_OK),
                    "suggested_path": suggested_backup_dir,
                }
            )
        except OSError:
            continue

    drives.sort(key=lambda d: (0 if d["is_internal"] else 1, d["volume_name"].lower()))
    return drives


def benchmark_drive_speed(target_dir: str, size_mb: int = 32) -> Dict[str, Any]:
    """Measure sequential write & read speed (MB/s) on the chosen drive using a temp file."""
    info = inspect_storage_path(target_dir)
    if not info["is_mounted"]:
        raise RuntimeError(f"Drive is not mounted: {target_dir}")
    if not info["writable"]:
        raise PermissionError(f"Target path is not writable: {info['anchor_path']}")
    if info["free_bytes"] < (size_mb + 64) * 1024 * 1024:
        raise RuntimeError("Insufficient free space on drive to run speed benchmark")

    test_dir = Path(info["anchor_path"])
    temp_file = test_dir / f".icloudvault_speedtest_{os.getpid()}_{int(time.time())}.tmp"
    chunk = os.urandom(1024 * 1024)  # 1 MiB random bytes avoids APFS sparse/zero compression
    total_bytes = size_mb * 1024 * 1024

    try:
        t0 = time.perf_counter()
        with open(temp_file, "wb", buffering=0) as f:
            for _ in range(size_mb):
                f.write(chunk)
            os.fsync(f.fileno())
        write_elapsed = max(0.001, time.perf_counter() - t0)
        write_mbytes_s = (total_bytes / (1024 * 1024)) / write_elapsed

        t1 = time.perf_counter()
        with open(temp_file, "rb") as f:
            while f.read(1024 * 1024):
                pass
        read_elapsed = max(0.001, time.perf_counter() - t1)
        read_mbytes_s = (total_bytes / (1024 * 1024)) / read_elapsed

        return {
            "volume_name": info["volume_name"],
            "mount_point": info["mount_point"],
            "test_size_mb": size_mb,
            "write_mbytes_s": round(write_mbytes_s, 2),
            "read_mbytes_s": round(read_mbytes_s, 2),
            "tested_at": time.time(),
        }
    finally:
        try:
            if temp_file.exists():
                temp_file.unlink()
        except OSError:
            pass


def _resolve_solid_state(info: Dict[str, Any]) -> Optional[bool]:
    """Resolve SolidState flag from volume plist or its ParentWholeDisk."""
    if "SolidState" in info and info["SolidState"] is not None:
        return bool(info["SolidState"])
    parent = info.get("ParentWholeDisk")
    if parent:
        parent_info = _diskutil_info(f"/dev/{parent}")
        if "SolidState" in parent_info and parent_info["SolidState"] is not None:
            return bool(parent_info["SolidState"])
    return None


def _classify_drive_profile(
    is_internal: bool,
    protocol: str,
    solid_state: Optional[bool],
    write_mbytes_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Determine hardware class and optimal parallel stream count."""
    proto_upper = (protocol or "").strip().upper()
    if proto_upper in {"SMB", "AFP", "NFS", "WEBDAV"}:
        streams = 4 if (write_mbytes_s is not None and write_mbytes_s >= 100.0) else 2
        return {
            "device_type": "Network Share",
            "recommended_concurrency": streams,
            "reason": f"{protocol} network share ({streams} streams prevents SMB/NAS contention)",
        }

    if is_internal:
        if solid_state is False:
            streams = 2 if (write_mbytes_s is not None and write_mbytes_s < 45.0) else 4
            return {
                "device_type": "Internal HDD",
                "recommended_concurrency": streams,
                "reason": f"Internal spinning disk ({streams} streams avoids head thrashing)",
            }
        return {
            "device_type": "Internal SSD",
            "recommended_concurrency": 8,
            "reason": f"High-speed internal {protocol} SSD (8 parallel streams)",
        }

    # External drive: combine SolidState metadata + measured write throughput
    is_fast_ssd = solid_state is True or (write_mbytes_s is not None and write_mbytes_s >= 220.0)
    if is_fast_ssd:
        streams = 8 if (write_mbytes_s is None or write_mbytes_s >= 250.0) else 6
        return {
            "device_type": "External SSD",
            "recommended_concurrency": streams,
            "reason": f"External {protocol} SSD ({streams} parallel streams)",
        }

    if write_mbytes_s is not None and write_mbytes_s < 45.0:
        return {
            "device_type": "External Slow USB / SD",
            "recommended_concurrency": 2,
            "reason": f"Slow external storage ({write_mbytes_s:.1f} MB/s write -> 2 gentle streams)",
        }

    return {
        "device_type": "External USB HDD",
        "recommended_concurrency": 4,
        "reason": f"External {protocol} hard drive (4 streams avoids SMR/HDD head thrashing)",
    }


def auto_tune_drive(
    target_path: str, measure_speed: bool = True, force: bool = False
) -> Dict[str, Any]:
    """Auto-detect plugged-in drive type & write speed and choose optimal concurrency."""
    info = inspect_storage_path(target_path)
    cache_key = (str(info["mount_point"]), int(info["st_dev"]))
    now = time.monotonic()
    if not force:
        with _AUTO_TUNE_CACHE_LOCK:
            cached = _AUTO_TUNE_CACHE.get(cache_key)
            if cached and (now - cached[0]) < 300.0:
                return dict(cached[1])

    write_mb: Optional[float] = None
    read_mb: Optional[float] = None
    tested_at: Optional[float] = None
    if (
        measure_speed
        and info["is_mounted"]
        and info["writable"]
        and info["free_bytes"] >= 72 * 1024 * 1024
    ):
        try:
            bench = benchmark_drive_speed(target_path, size_mb=8)
            write_mb = float(bench["write_mbytes_s"])
            read_mb = float(bench["read_mbytes_s"])
            tested_at = float(bench["tested_at"])
        except Exception:
            pass

    profile = _classify_drive_profile(
        is_internal=bool(info["is_internal"]),
        protocol=str(info["protocol"]),
        solid_state=info.get("solid_state"),
        write_mbytes_s=write_mb,
    )
    result = {
        "volume_name": info["volume_name"],
        "mount_point": info["mount_point"],
        "st_dev": info["st_dev"],
        "is_internal": info["is_internal"],
        "protocol": info["protocol"],
        "solid_state": info.get("solid_state"),
        "device_type": profile["device_type"],
        "write_mbytes_s": write_mb,
        "read_mbytes_s": read_mb,
        "recommended_concurrency": profile["recommended_concurrency"],
        "reason": profile["reason"],
        "tested_at": tested_at,
    }
    with _AUTO_TUNE_CACHE_LOCK:
        _AUTO_TUNE_CACHE[cache_key] = (now, dict(result))
    return result
