"""In-App Gallery, thumbnail generation, Integrity Verification audit, CSV/JSON reports, and Safe iCloud Space Saver."""

from __future__ import annotations

import csv
import datetime
import hashlib
import io
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from tzlocal import get_localzone

from icloudpd.base import delete_photo, delete_photo_dry_run
from icloudpd.filename_policies import create_filename_builder
from icloudpd.paths import remove_unicode_chars
from pyicloud_ipd.file_match import FileMatchPolicy
from pyicloud_ipd.item_type import AssetItemType

from .backup_engine import BackupEngine, LOGGER
from .state_db import StateDB, get_app_support_dir


IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif", ".tif", ".tiff", ".dng", ".raw"}
VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".avi"}


def get_thumb_cache_dir() -> Path:
    override = os.environ.get("ICLOUD_VAULT_THUMB_DIR")
    base = Path(override) if override else (Path.home() / "Library" / "Caches" / "iCloudVault" / "thumbs")
    base.mkdir(parents=True, exist_ok=True)
    return base


def _safe_within_root(path_str: str, root_str: str) -> Optional[Path]:
    try:
        root = Path(os.path.expanduser(root_str)).resolve(strict=False)
        target = Path(os.path.expanduser(path_str)).resolve(strict=False)
        if target == root or root in target.parents:
            return target
    except OSError:
        return None
    return None


def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(524288)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


class GalleryAndCleaner:
    """Provides local gallery browsing, verification audits, report exports, and safe iCloud pruning."""

    def __init__(self, db: StateDB, engine: BackupEngine) -> None:
        self.db = db
        self.engine = engine
        self._lock = threading.Lock()
        self._space_saver_tokens: Dict[str, Dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # In-App Gallery
    # ------------------------------------------------------------------
    def list_gallery_items(
        self,
        target_dir: str,
        media_filter: str = "all",
        query: str = "",
        limit: int = 120,
        offset: int = 0,
    ) -> Dict[str, Any]:
        root = Path(os.path.expanduser(target_dir)).resolve(strict=False)
        if not root.exists():
            return {"items": [], "total": 0, "target_dir": str(root)}

        db_items = {
            row["full_path"]: row
            for row in self.db.list_synced_items(target_root=str(root), limit=20000)
        }

        all_entries: List[Dict[str, Any]] = []
        q_lower = (query or "").strip().lower()

        for dirpath, _dirnames, filenames in os.walk(str(root)):
            for fname in filenames:
                if fname.startswith(".") or fname.endswith(".part") or fname.endswith(".xmp"):
                    continue
                ext = os.path.splitext(fname)[1].lower()
                if ext not in IMAGE_EXTS and ext not in VIDEO_EXTS:
                    continue
                full = os.path.join(dirpath, fname)
                rel = os.path.relpath(full, str(root))
                is_vid = ext in VIDEO_EXTS
                is_live = is_vid and ("_HEVC." in fname or any(
                    os.path.exists(os.path.join(dirpath, os.path.splitext(fname)[0].replace("_HEVC", "") + ie))
                    for ie in (".HEIC", ".heic", ".JPG", ".jpg")
                ))
                mtype = "live" if is_live else ("video" if is_vid else "photo")

                if media_filter == "photo" and mtype != "photo":
                    continue
                if media_filter == "video" and mtype != "video":
                    continue
                if media_filter == "live" and mtype != "live":
                    continue
                if q_lower and q_lower not in rel.lower():
                    continue

                try:
                    st = os.stat(full)
                except OSError:
                    continue
                db_row = db_items.get(full)
                all_entries.append(
                    {
                        "filename": fname,
                        "rel_path": rel,
                        "full_path": full,
                        "media_type": mtype,
                        "size_bytes": st.st_size,
                        "mtime": db_row["created_ts"] if db_row and db_row.get("created_ts") else st.st_mtime,
                        "verified": bool(db_row and db_row.get("verified_at")),
                        "sha256": db_row.get("sha256", "") if db_row else "",
                        "album_name": db_row.get("album_name", "") if db_row else "",
                    }
                )

        all_entries.sort(key=lambda x: x["mtime"], reverse=True)
        total = len(all_entries)
        sliced = all_entries[offset : offset + limit]
        return {"items": sliced, "total": total, "target_dir": str(root)}

    def get_or_create_thumbnail(self, target_dir: str, rel_path: str) -> Optional[Path]:
        full = _safe_within_root(os.path.join(os.path.expanduser(target_dir), rel_path), target_dir)
        if not full or not full.is_file():
            return None
        st = full.stat()
        key = hashlib.sha256(f"{full}:{st.st_mtime_ns}:{st.st_size}".encode()).hexdigest()[:24]
        thumb_path = get_thumb_cache_dir() / f"{key}.jpg"
        if thumb_path.is_file() and thumb_path.stat().st_size > 0:
            return thumb_path

        ext = full.suffix.lower()
        if ext in VIDEO_EXTS:
            ffmpeg_bin = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
            if os.path.exists(ffmpeg_bin):
                subprocess.run(
                    [
                        ffmpeg_bin,
                        "-y",
                        "-ss",
                        "00:00:00.5",
                        "-i",
                        str(full),
                        "-vframes",
                        "1",
                        "-vf",
                        "scale=360:-1",
                        "-q:v",
                        "4",
                        str(thumb_path),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8,
                    check=False,
                )
        else:
            subprocess.run(
                [
                    "/usr/bin/sips",
                    "-s",
                    "format",
                    "jpeg",
                    "-s",
                    "formatOptions",
                    "80",
                    "-Z",
                    "360",
                    str(full),
                    "--out",
                    str(thumb_path),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                check=False,
            )

        if thumb_path.is_file() and thumb_path.stat().st_size > 0:
            return thumb_path
        if ext in {".jpg", ".jpeg", ".png", ".gif", ".webp"}:
            return full
        return None

    # ------------------------------------------------------------------
    # Integrity Verification & Backup Report Export
    # ------------------------------------------------------------------
    def run_integrity_audit(self, target_dir: str, compute_hashes: bool = True) -> Dict[str, Any]:
        root = str(Path(os.path.expanduser(target_dir)).resolve(strict=False))
        items = self.db.list_synced_items(target_root=root, limit=50000)
        checked = 0
        verified_ok = 0
        missing: List[Dict[str, Any]] = []
        size_mismatch: List[Dict[str, Any]] = []
        hash_mismatch: List[Dict[str, Any]] = []

        for item in items:
            if item["status"] == "failed":
                continue
            checked += 1
            fpath = Path(item["full_path"])
            if not fpath.is_file():
                missing.append({"filename": item["filename"], "rel_path": item["rel_path"], "reason": "Missing from disk"})
                continue

            actual_size = fpath.stat().st_size
            expected_size = int(item.get("size_bytes") or 0)
            if expected_size > 0 and actual_size != expected_size:
                size_mismatch.append(
                    {
                        "filename": item["filename"],
                        "rel_path": item["rel_path"],
                        "expected_size": expected_size,
                        "actual_size": actual_size,
                        "reason": f"Size {actual_size} != {expected_size}",
                    }
                )
                continue

            actual_hash = ""
            if compute_hashes:
                actual_hash = compute_file_sha256(fpath)
                recorded_hash = item.get("sha256") or ""
                if recorded_hash and actual_hash != recorded_hash:
                    hash_mismatch.append(
                        {
                            "filename": item["filename"],
                            "rel_path": item["rel_path"],
                            "reason": "SHA-256 checksum mismatch",
                        }
                    )
                    continue
                self.db.mark_item_verified(item["id"], actual_hash)
            verified_ok += 1

        failed_items = self.db.get_failed_items(target_root=root)
        return {
            "target_root": root,
            "checked_at": time.time(),
            "total_checked": checked,
            "verified_ok": verified_ok,
            "missing_count": len(missing),
            "size_mismatch_count": len(size_mismatch),
            "hash_mismatch_count": len(hash_mismatch),
            "failed_count": len(failed_items),
            "issues": missing + size_mismatch + hash_mismatch,
            "failed_items": failed_items,
        }

    def export_manifest(self, target_dir: str, fmt: str = "csv") -> Tuple[str, str, str]:
        root = str(Path(os.path.expanduser(target_dir)).resolve(strict=False))
        items = self.db.list_synced_items(target_root=root, limit=100000)
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")

        if fmt.lower() == "json":
            payload = json.dumps(
                {"exported_at": time.time(), "target_root": root, "count": len(items), "items": items},
                indent=2,
            )
            return f"icloud_vault_manifest_{stamp}.json", "application/json", payload

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "filename",
                "rel_path",
                "media_type",
                "size_bytes",
                "sha256",
                "status",
                "created_iso",
                "verified_iso",
                "error_msg",
            ]
        )
        for it in items:
            created_iso = (
                datetime.datetime.fromtimestamp(it["created_ts"]).isoformat()
                if it.get("created_ts")
                else ""
            )
            verified_iso = (
                datetime.datetime.fromtimestamp(it["verified_at"]).isoformat()
                if it.get("verified_at")
                else ""
            )
            writer.writerow(
                [
                    it["filename"],
                    it["rel_path"],
                    it["media_type"],
                    it["size_bytes"],
                    it.get("sha256", ""),
                    it["status"],
                    created_iso,
                    verified_iso,
                    it.get("error_msg", ""),
                ]
            )
        return f"icloud_vault_manifest_{stamp}.csv", "text/csv", buf.getvalue()

    # ------------------------------------------------------------------
    # Safe iCloud Space Saver (Strict Dry-Run First!)
    # ------------------------------------------------------------------
    def preview_space_saver(
        self,
        older_than_days: int = 90,
        limit: int = 200,
        account_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Dry-run scan finding iCloud items confirmed safely backed up locally."""
        settings = self.db.get_settings()
        target_dir = str(Path(os.path.expanduser(settings["target_dir"])).resolve(strict=False))
        acct, icloud = self.engine._ensure_icloud_session(account_id)

        synced_rows = self.db.list_synced_items(target_root=target_dir, account_id=acct["id"], limit=100000)
        verified_by_asset: Dict[str, Dict[str, Any]] = {}
        for row in synced_rows:
            if row["status"] in {"downloaded", "verified"} and os.path.isfile(row["full_path"]):
                if os.path.getsize(row["full_path"]) >= int(row.get("size_bytes") or 0):
                    verified_by_asset[row["asset_id"]] = row

        cutoff = datetime.datetime.now(get_localzone()) - datetime.timedelta(days=max(0, int(older_than_days)))
        library_name = settings.get("library") or acct.get("default_library") or "PrimarySync"
        lib, album = self.engine._select_library_and_album(icloud, library_name, settings.get("album", ""))
        cleaner = (lambda s: s) if settings.get("keep_unicode", True) else remove_unicode_chars
        fb = create_filename_builder(FileMatchPolicy.NAME_SIZE_DEDUP_WITH_SUFFIX, cleaner)

        candidates: List[Dict[str, Any]] = []
        matched_assets: List[Tuple[Any, str]] = []
        total_reclaim_bytes = 0

        for photo in album:
            if photo.id not in verified_by_asset:
                continue
            try:
                created_local = photo.created.astimezone(get_localzone())
            except Exception:
                created_local = photo.created
            if older_than_days > 0 and created_local > cutoff:
                continue
            local_row = verified_by_asset[photo.id]
            delete_photo_dry_run(LOGGER, lib, photo, fb)
            size_b = int(local_row.get("size_bytes") or photo.size or 0)
            total_reclaim_bytes += size_b
            matched_assets.append((photo, local_row["rel_path"]))
            candidates.append(
                {
                    "asset_id": photo.id,
                    "filename": fb(photo),
                    "local_rel_path": local_row["rel_path"],
                    "size_bytes": size_b,
                    "created_ts": created_local.timestamp(),
                    "media_type": "video" if photo.item_type == AssetItemType.MOVIE else "photo",
                }
            )
            if len(candidates) >= limit:
                break

        token = secrets.token_urlsafe(16)
        with self._lock:
            self._space_saver_tokens[token] = {
                "created_at": time.time(),
                "account_id": acct["id"],
                "library": lib,
                "filename_builder": fb,
                "assets": matched_assets,
                "count": len(candidates),
            }

        return {
            "dry_run": True,
            "confirmation_token": token,
            "older_than_days": older_than_days,
            "candidate_count": len(candidates),
            "reclaimable_bytes": total_reclaim_bytes,
            "candidates": candidates,
        }

    def execute_space_saver(self, confirmation_token: str, typed_count: str) -> Dict[str, Any]:
        with self._lock:
            plan = self._space_saver_tokens.get(confirmation_token)
        if not plan:
            return {"ok": False, "error": "Dry-run preview expired or invalid. Run Dry-Run Preview first."}
        if time.time() - plan["created_at"] > 600:
            return {"ok": False, "error": "Preview expired (>10 minutes). Please re-run Dry-Run Preview."}
        expected = str(plan["count"])
        if str(typed_count).strip() != expected:
            return {"ok": False, "error": f"Confirmation mismatch: type '{expected}' to confirm moving these items to iCloud Recently Deleted."}

        with self._lock:
            self._space_saver_tokens.pop(confirmation_token, None)

        deleted = 0
        failed = 0
        lib = plan["library"]
        fb = plan["filename_builder"]
        acct_id = plan["account_id"]

        for photo, rel_path in plan["assets"]:
            try:
                if delete_photo(LOGGER, lib, photo, fb):
                    self.db.mark_item_deleted_from_icloud(acct_id, photo.id)
                    deleted += 1
                else:
                    failed += 1
            except Exception:
                failed += 1

        self.engine.telemetry.log(
            "info",
            f"Space Saver moved {deleted} verified-backed-up items to iCloud Recently Deleted ({failed} failed).",
        )
        return {"ok": True, "deleted": deleted, "failed": failed}
