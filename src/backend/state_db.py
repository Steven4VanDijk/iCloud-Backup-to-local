"""SQLite persistence for accounts, backup runs, synced items, and app settings."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional


DEFAULT_SETTINGS: Dict[str, Any] = {
    "target_dir": os.path.expanduser("~/Pictures/iCloud Vault"),
    "folder_structure": "{:%Y/%m/%d}",
    "folder_preset": "ymd",
    "size": "original",
    "raw_policy": "as-is",
    "live_photo_size": "original",
    "live_photo_mov_policy": "suffix",
    "include_photos": True,
    "include_videos": True,
    "include_live_photos": True,
    "include_screenshots": True,
    "library": "PrimarySync",
    "album": "",
    "recent_limit": 0,
    "until_found": 0,
    "created_after": "",
    "created_before": "",
    "exclude_patterns": "",
    "set_exif_datetime": True,
    "xmp_sidecar": False,
    "keep_unicode": True,
    "prevent_sleep": True,
    "verify_checksum_after": True,
    "bandwidth_limit_mbps": 0.0,
    "theme": "auto",
    "automation_enabled": False,
    "automation_on_mount": False,
    "automation_mount_uuid": "",
    "automation_mount_name": "",
    "automation_schedule": "daily",
    "automation_hour": 2,
    "automation_minute": 0,
}


def get_app_support_dir() -> Path:
    """Return Application Support directory for iCloud Vault, respecting test overrides."""
    override = os.environ.get("ICLOUD_VAULT_DATA_DIR")
    if override:
        path = Path(override)
    else:
        path = Path.home() / "Library" / "Application Support" / "iCloudVault"
    path.mkdir(parents=True, exist_ok=True)
    return path


def normalize_target_root(path: str) -> str:
    """Resolve symlinks (e.g. /var -> /private/var on macOS) for consistent target_root keys."""
    return str(Path(os.path.expanduser(path)).resolve(strict=False))


class StateDB:
    """Thread-safe SQLite store for iCloud Vault state."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = db_path or (get_app_support_dir() / "vault.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    apple_id TEXT UNIQUE NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    domain TEXT NOT NULL DEFAULT 'com',
                    adp_web_access INTEGER NOT NULL DEFAULT 0,
                    cookie_dir TEXT NOT NULL,
                    save_in_keychain INTEGER NOT NULL DEFAULT 1,
                    default_library TEXT NOT NULL DEFAULT 'PrimarySync',
                    bandwidth_limit_mbps REAL NOT NULL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 0,
                    last_auth_at REAL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER,
                    started_at REAL NOT NULL,
                    finished_at REAL,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    target_dir TEXT NOT NULL,
                    total_items INTEGER NOT NULL DEFAULT 0,
                    completed_items INTEGER NOT NULL DEFAULT 0,
                    skipped_items INTEGER NOT NULL DEFAULT 0,
                    failed_items INTEGER NOT NULL DEFAULT 0,
                    total_bytes INTEGER NOT NULL DEFAULT 0,
                    downloaded_bytes INTEGER NOT NULL DEFAULT 0,
                    avg_net_mbps REAL NOT NULL DEFAULT 0,
                    avg_disk_mbytes_s REAL NOT NULL DEFAULT 0,
                    elapsed_seconds REAL NOT NULL DEFAULT 0,
                    error_summary TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE SET NULL
                );

                CREATE TABLE IF NOT EXISTS synced_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER,
                    asset_id TEXT NOT NULL,
                    version_key TEXT NOT NULL DEFAULT 'original',
                    filename TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    full_path TEXT NOT NULL,
                    target_root TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    sha256 TEXT NOT NULL DEFAULT '',
                    checksum_b64 TEXT NOT NULL DEFAULT '',
                    media_type TEXT NOT NULL DEFAULT 'photo',
                    is_screenshot INTEGER NOT NULL DEFAULT 0,
                    is_live_photo INTEGER NOT NULL DEFAULT 0,
                    album_name TEXT NOT NULL DEFAULT '',
                    created_ts REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'downloaded',
                    error_msg TEXT NOT NULL DEFAULT '',
                    verified_at REAL,
                    deleted_from_icloud_at REAL,
                    updated_at REAL NOT NULL,
                    UNIQUE(account_id, asset_id, version_key, target_root),
                    FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_synced_target_status
                    ON synced_items(target_root, status);
                CREATE INDEX IF NOT EXISTS idx_synced_created
                    ON synced_items(created_ts DESC);
                """
            )
            for key, val in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value_json) VALUES (?, ?)",
                    (key, json.dumps(val)),
                )

    def get_settings(self) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT key, value_json FROM settings").fetchall()
            merged = dict(DEFAULT_SETTINGS)
            for row in rows:
                try:
                    merged[row["key"]] = json.loads(row["value_json"])
                except json.JSONDecodeError:
                    pass
            return merged

    def update_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            for key, val in updates.items():
                if key in DEFAULT_SETTINGS:
                    conn.execute(
                        """
                        INSERT INTO settings(key, value_json) VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json
                        """,
                        (key, json.dumps(val)),
                    )
        return self.get_settings()

    def list_accounts(self) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM accounts ORDER BY is_active DESC, id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_active_account(self) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM accounts WHERE is_active = 1 ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if row:
                return dict(row)
            row = conn.execute("SELECT * FROM accounts ORDER BY id ASC LIMIT 1").fetchone()
            return dict(row) if row else None

    def get_account(self, account_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
            return dict(row) if row else None

    def upsert_account(
        self,
        apple_id: str,
        label: str = "",
        domain: str = "com",
        adp_web_access: bool = False,
        save_in_keychain: bool = True,
        default_library: str = "PrimarySync",
        bandwidth_limit_mbps: float = 0.0,
        set_active: bool = True,
    ) -> Dict[str, Any]:
        apple_id_clean = apple_id.strip()
        if not apple_id_clean:
            raise ValueError("Apple ID cannot be empty")
        domain_clean = "cn" if domain == "cn" else "com"
        safe_slug = "".join(c if c.isalnum() else "_" for c in apple_id_clean.lower())
        cookie_dir = str(get_app_support_dir() / "cookies" / safe_slug)
        Path(cookie_dir).mkdir(parents=True, exist_ok=True)
        now = time.time()

        with self._lock, self._connect() as conn:
            if set_active:
                conn.execute("UPDATE accounts SET is_active = 0")
            conn.execute(
                """
                INSERT INTO accounts(
                    apple_id, label, domain, adp_web_access, cookie_dir,
                    save_in_keychain, default_library, bandwidth_limit_mbps,
                    is_active, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(apple_id) DO UPDATE SET
                    label = excluded.label,
                    domain = excluded.domain,
                    adp_web_access = excluded.adp_web_access,
                    save_in_keychain = excluded.save_in_keychain,
                    default_library = excluded.default_library,
                    bandwidth_limit_mbps = excluded.bandwidth_limit_mbps,
                    is_active = CASE WHEN ? THEN 1 ELSE accounts.is_active END
                """,
                (
                    apple_id_clean,
                    label or apple_id_clean.split("@")[0],
                    domain_clean,
                    int(bool(adp_web_access)),
                    cookie_dir,
                    int(bool(save_in_keychain)),
                    default_library or "PrimarySync",
                    float(bandwidth_limit_mbps or 0.0),
                    int(bool(set_active)),
                    now,
                    int(bool(set_active)),
                ),
            )
            row = conn.execute(
                "SELECT * FROM accounts WHERE apple_id = ?", (apple_id_clean,)
            ).fetchone()
            return dict(row)

    def set_active_account(self, account_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE accounts SET is_active = 0")
            conn.execute("UPDATE accounts SET is_active = 1 WHERE id = ?", (account_id,))
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            return dict(row) if row else None

    def mark_account_authenticated(self, account_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE accounts SET last_auth_at = ? WHERE id = ?",
                (time.time(), account_id),
            )

    def delete_account(self, account_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            active = conn.execute("SELECT id FROM accounts WHERE is_active = 1").fetchone()
            if not active:
                first = conn.execute("SELECT id FROM accounts ORDER BY id ASC LIMIT 1").fetchone()
                if first:
                    conn.execute("UPDATE accounts SET is_active = 1 WHERE id = ?", (first["id"],))

    def create_run(self, account_id: Optional[int], mode: str, target_dir: str) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO runs(account_id, started_at, mode, status, target_dir)
                VALUES (?, ?, ?, 'running', ?)
                """,
                (account_id, time.time(), mode, target_dir),
            )
            return int(cur.lastrowid)

    def finish_run(self, run_id: int, stats: Dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE runs SET
                    finished_at = ?,
                    status = ?,
                    total_items = ?,
                    completed_items = ?,
                    skipped_items = ?,
                    failed_items = ?,
                    total_bytes = ?,
                    downloaded_bytes = ?,
                    avg_net_mbps = ?,
                    avg_disk_mbytes_s = ?,
                    elapsed_seconds = ?,
                    error_summary = ?
                WHERE id = ?
                """,
                (
                    time.time(),
                    stats.get("status", "completed"),
                    int(stats.get("total_items", 0)),
                    int(stats.get("completed_items", 0)),
                    int(stats.get("skipped_items", 0)),
                    int(stats.get("failed_items", 0)),
                    int(stats.get("total_bytes", 0)),
                    int(stats.get("downloaded_bytes", 0)),
                    float(stats.get("avg_net_mbps", 0.0)),
                    float(stats.get("avg_disk_mbytes_s", 0.0)),
                    float(stats.get("elapsed_seconds", 0.0)),
                    str(stats.get("error_summary", "")),
                    run_id,
                ),
            )

    def list_runs(self, limit: int = 25) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT r.*, a.apple_id
                FROM runs r
                LEFT JOIN accounts a ON a.id = r.account_id
                ORDER BY r.started_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_synced_item(self, item: Dict[str, Any]) -> None:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO synced_items(
                    account_id, asset_id, version_key, filename, rel_path, full_path,
                    target_root, size_bytes, sha256, checksum_b64, media_type,
                    is_screenshot, is_live_photo, album_name, created_ts,
                    status, error_msg, verified_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, asset_id, version_key, target_root) DO UPDATE SET
                    filename = excluded.filename,
                    rel_path = excluded.rel_path,
                    full_path = excluded.full_path,
                    size_bytes = excluded.size_bytes,
                    sha256 = CASE WHEN excluded.sha256 != '' THEN excluded.sha256 ELSE synced_items.sha256 END,
                    checksum_b64 = excluded.checksum_b64,
                    media_type = excluded.media_type,
                    is_screenshot = excluded.is_screenshot,
                    is_live_photo = excluded.is_live_photo,
                    album_name = excluded.album_name,
                    created_ts = excluded.created_ts,
                    status = excluded.status,
                    error_msg = excluded.error_msg,
                    verified_at = COALESCE(excluded.verified_at, synced_items.verified_at),
                    updated_at = excluded.updated_at
                """,
                (
                    item.get("account_id"),
                    item["asset_id"],
                    item.get("version_key", "original"),
                    item["filename"],
                    item["rel_path"],
                    item["full_path"],
                    item["target_root"],
                    int(item.get("size_bytes", 0)),
                    item.get("sha256", ""),
                    item.get("checksum_b64", ""),
                    item.get("media_type", "photo"),
                    int(bool(item.get("is_screenshot", False))),
                    int(bool(item.get("is_live_photo", False))),
                    item.get("album_name", ""),
                    float(item.get("created_ts", 0.0)),
                    item.get("status", "downloaded"),
                    item.get("error_msg", ""),
                    item.get("verified_at"),
                    now,
                ),
            )

    def get_failed_items(
        self, target_root: Optional[str] = None, account_id: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        query = "SELECT * FROM synced_items WHERE status = 'failed'"
        params: List[Any] = []
        if target_root:
            query += " AND target_root = ?"
            params.append(target_root)
        if account_id is not None:
            query += " AND account_id = ?"
            params.append(account_id)
        query += " ORDER BY updated_at DESC"
        with self._lock, self._connect() as conn:
            return [dict(r) for r in conn.execute(query, params).fetchall()]

    def list_synced_items(
        self,
        target_root: Optional[str] = None,
        status: Optional[str] = None,
        account_id: Optional[int] = None,
        limit: int = 5000,
    ) -> List[Dict[str, Any]]:
        query = "SELECT * FROM synced_items WHERE 1=1"
        params: List[Any] = []
        if target_root:
            query += " AND target_root = ?"
            params.append(target_root)
        if status:
            query += " AND status = ?"
            params.append(status)
        if account_id is not None:
            query += " AND account_id = ?"
            params.append(account_id)
        query += " ORDER BY created_ts DESC, id DESC LIMIT ?"
        params.append(limit)
        with self._lock, self._connect() as conn:
            return [dict(r) for r in conn.execute(query, params).fetchall()]

    def mark_item_verified(self, item_id: int, sha256_hex: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE synced_items
                SET verified_at = ?, sha256 = CASE WHEN ? != '' THEN ? ELSE sha256 END, status = 'verified'
                WHERE id = ?
                """,
                (time.time(), sha256_hex, sha256_hex, item_id),
            )

    def mark_item_deleted_from_icloud(self, account_id: int, asset_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE synced_items
                SET deleted_from_icloud_at = ?
                WHERE account_id = ? AND asset_id = ?
                """,
                (time.time(), account_id, asset_id),
            )
