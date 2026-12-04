"""SQLite persistence with AES-256-GCM encrypted account credentials metadata & strict permissions."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from .crypto_vault import CryptoVault, enforce_private_permissions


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
    "library": "__ALL__",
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
    "download_concurrency": 4,
    "auto_tune_concurrency": True,
    "sidebar_collapsed": False,
    "dashboard_widgets": {
        "progress": True,
        "net_speed": True,
        "disk_speed": True,
        "drive_usage": True,
        "backup_time": True,
        "speed_chart": True,
        "current_file": True,
        "preflight": True,
        "activity_log": True,
    },
    "dashboard_order": {
        "home": [
            "control_bar",
            "progress",
            "current_file",
            "kpis",
            "speed_chart",
            "preflight",
            "activity_log",
        ],
        "kpis": ["net_speed", "disk_speed", "drive_usage", "backup_time"],
    },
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
    """Return Application Support directory for iCloud Vault with 0700 owner-only permissions."""
    override = os.environ.get("ICLOUD_VAULT_DATA_DIR")
    if override:
        path = Path(override)
    else:
        path = Path.home() / "Library" / "Application Support" / "iCloudVault"
    path.mkdir(parents=True, exist_ok=True)
    enforce_private_permissions(path, is_dir=True)
    return path


def normalize_target_root(path: str) -> str:
    """Resolve symlinks (e.g. /var -> /private/var on macOS) for consistent target_root keys."""
    return str(Path(os.path.expanduser(path)).resolve(strict=False))


class StateDB:
    """Thread-safe SQLite store for iCloud Vault state."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = db_path or (get_app_support_dir() / "vault.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        enforce_private_permissions(self.db_path.parent, is_dir=True)
        self.vault = CryptoVault(self.db_path.parent)
        self._lock = threading.RLock()
        self._init_schema()
        enforce_private_permissions(self.db_path, is_dir=False)

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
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
                    apple_id_hmac TEXT NOT NULL DEFAULT '',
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

                CREATE TABLE IF NOT EXISTS scan_checkpoints (
                    account_id INTEGER NOT NULL,
                    target_root TEXT NOT NULL,
                    library TEXT NOT NULL,
                    album TEXT NOT NULL,
                    filters_sig TEXT NOT NULL,
                    lib_idx INTEGER NOT NULL DEFAULT 0,
                    next_offset INTEGER NOT NULL DEFAULT 0,
                    lib_counts_json TEXT NOT NULL DEFAULT '[]',
                    completed INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (account_id, target_root, library, album, filters_sig),
                    FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE
                );
                """
            )
            # Migrate older v1.0/v1.1 tables cleanly to encrypted account identifiers
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(accounts)").fetchall()}
            if "apple_id_hmac" not in cols:
                conn.execute("ALTER TABLE accounts ADD COLUMN apple_id_hmac TEXT NOT NULL DEFAULT ''")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_accounts_hmac ON accounts(apple_id_hmac)"
            )
            legacy_rows = conn.execute("SELECT id, apple_id, label, apple_id_hmac FROM accounts").fetchall()
            for row in legacy_rows:
                raw_email = row["apple_id"]
                raw_label = row["label"]
                needs_update = False
                plain_email = raw_email
                if raw_email.startswith("enc:"):
                    try:
                        plain_email = self.vault.decrypt_str(raw_email, "acct.apple_id")
                    except ValueError:
                        continue
                else:
                    needs_update = True
                enc_email = raw_email if raw_email.startswith("enc:") else self.vault.encrypt_str(plain_email, "acct.apple_id")
                enc_label = raw_label if raw_label.startswith("enc:") else self.vault.encrypt_str(raw_label, "acct.label")
                blind = self.vault.blind_index(plain_email)
                if needs_update or row["apple_id_hmac"] != blind or not raw_label.startswith("enc:"):
                    conn.execute(
                        "UPDATE accounts SET apple_id = ?, apple_id_hmac = ?, label = ? WHERE id = ?",
                        (enc_email, blind, enc_label, row["id"]),
                    )

            for key, val in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value_json) VALUES (?, ?)",
                    (key, json.dumps(val)),
                )

    def _decrypt_account_row(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        try:
            d["apple_id"] = self.vault.decrypt_str(d.get("apple_id", ""), "acct.apple_id")
        except ValueError:
            d["apple_id"] = ""
        try:
            d["label"] = self.vault.decrypt_str(d.get("label", ""), "acct.label")
        except ValueError:
            d["label"] = ""
        d.pop("apple_id_hmac", None)
        return d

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
            return [self._decrypt_account_row(r) for r in rows]

    def get_active_account(self) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM accounts WHERE is_active = 1 ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if row:
                return self._decrypt_account_row(row)
            row = conn.execute("SELECT * FROM accounts ORDER BY id ASC LIMIT 1").fetchone()
            return self._decrypt_account_row(row) if row else None

    def get_account(self, account_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
            return self._decrypt_account_row(row) if row else None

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
            raise ValueError("Email (Apple ID) cannot be empty")
        domain_clean = "cn" if domain == "cn" else "com"
        blind = self.vault.blind_index(apple_id_clean)
        cookie_dir = str(self.db_path.parent / "cookies" / blind[:24])
        Path(cookie_dir).mkdir(parents=True, exist_ok=True)
        enforce_private_permissions(Path(cookie_dir), is_dir=True)

        label_plain = (label or "").strip() or apple_id_clean.split("@")[0]
        enc_email = self.vault.encrypt_str(apple_id_clean, "acct.apple_id")
        enc_label = self.vault.encrypt_str(label_plain, "acct.label")
        now = time.time()

        with self._lock, self._connect() as conn:
            if set_active:
                conn.execute("UPDATE accounts SET is_active = 0")
            existing = conn.execute(
                "SELECT id FROM accounts WHERE apple_id_hmac = ?", (blind,)
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE accounts SET
                        apple_id = ?,
                        label = ?,
                        domain = ?,
                        adp_web_access = ?,
                        cookie_dir = ?,
                        save_in_keychain = ?,
                        default_library = ?,
                        bandwidth_limit_mbps = ?,
                        is_active = CASE WHEN ? THEN 1 ELSE is_active END
                    WHERE id = ?
                    """,
                    (
                        enc_email,
                        enc_label,
                        domain_clean,
                        int(bool(adp_web_access)),
                        cookie_dir,
                        int(bool(save_in_keychain)),
                        default_library or "PrimarySync",
                        float(bandwidth_limit_mbps or 0.0),
                        int(bool(set_active)),
                        existing["id"],
                    ),
                )
                row = conn.execute("SELECT * FROM accounts WHERE id = ?", (existing["id"],)).fetchone()
            else:
                cur = conn.execute(
                    """
                    INSERT INTO accounts(
                        apple_id, apple_id_hmac, label, domain, adp_web_access, cookie_dir,
                        save_in_keychain, default_library, bandwidth_limit_mbps,
                        is_active, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        enc_email,
                        blind,
                        enc_label,
                        domain_clean,
                        int(bool(adp_web_access)),
                        cookie_dir,
                        int(bool(save_in_keychain)),
                        default_library or "PrimarySync",
                        float(bandwidth_limit_mbps or 0.0),
                        int(bool(set_active)),
                        now,
                    ),
                )
                row = conn.execute("SELECT * FROM accounts WHERE id = ?", (cur.lastrowid,)).fetchone()
            return self._decrypt_account_row(row)

    def set_active_account(self, account_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE accounts SET is_active = 0")
            conn.execute("UPDATE accounts SET is_active = 1 WHERE id = ?", (account_id,))
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            return self._decrypt_account_row(row) if row else None

    def mark_account_authenticated(self, account_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE accounts SET last_auth_at = ? WHERE id = ?",
                (time.time(), account_id),
            )

    def delete_account(self, account_id: int) -> None:
        acct = self.get_account(account_id)
        if acct:
            cdir = Path(acct["cookie_dir"])
            self.vault.wipe_runtime_dir(cdir)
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
                SELECT r.*, a.apple_id AS encrypted_apple_id
                FROM runs r
                LEFT JOIN accounts a ON a.id = r.account_id
                ORDER BY r.started_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                enc_id = d.pop("encrypted_apple_id", "") or ""
                try:
                    d["apple_id"] = self.vault.decrypt_str(enc_id, "acct.apple_id") if enc_id else ""
                except ValueError:
                    d["apple_id"] = ""
                out.append(d)
            return out

    def upsert_synced_item(self, item: Dict[str, Any]) -> None:
        self.upsert_synced_items_batch([item])

    def upsert_synced_items_batch(self, items: List[Dict[str, Any]]) -> None:
        if not items:
            return
        now = time.time()
        sql = """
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
        """
        rows = [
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
            )
            for item in items
        ]
        with self._lock, self._connect() as conn:
            conn.executemany(sql, rows)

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

    def get_scan_checkpoint(
        self,
        account_id: int,
        target_root: str,
        library: str,
        album: str,
        filters_sig: str,
    ) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM scan_checkpoints
                WHERE account_id = ? AND target_root = ? AND library = ? AND album = ? AND filters_sig = ?
                """,
                (account_id, target_root, library, album, filters_sig),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            try:
                d["lib_counts"] = json.loads(d.get("lib_counts_json") or "[]")
            except json.JSONDecodeError:
                d["lib_counts"] = []
            d["completed"] = bool(d.get("completed"))
            return d

    def upsert_scan_checkpoint(
        self,
        account_id: int,
        target_root: str,
        library: str,
        album: str,
        filters_sig: str,
        lib_idx: int,
        next_offset: int,
        lib_counts: List[int],
        completed: bool = False,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO scan_checkpoints (
                    account_id, target_root, library, album, filters_sig,
                    lib_idx, next_offset, lib_counts_json, completed, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, target_root, library, album, filters_sig)
                DO UPDATE SET
                    lib_idx = excluded.lib_idx,
                    next_offset = excluded.next_offset,
                    lib_counts_json = excluded.lib_counts_json,
                    completed = excluded.completed,
                    updated_at = excluded.updated_at
                """,
                (
                    account_id,
                    target_root,
                    library,
                    album,
                    filters_sig,
                    int(lib_idx),
                    max(0, int(next_offset)),
                    json.dumps(list(lib_counts)),
                    1 if completed else 0,
                    time.time(),
                ),
            )

    def clear_scan_checkpoints(
        self, account_id: Optional[int] = None, target_root: Optional[str] = None
    ) -> int:
        query = "DELETE FROM scan_checkpoints WHERE 1=1"
        params: List[Any] = []
        if account_id is not None:
            query += " AND account_id = ?"
            params.append(account_id)
        if target_root is not None:
            query += " AND target_root = ?"
            params.append(target_root)
        with self._lock, self._connect() as conn:
            cur = conn.execute(query, params)
            return int(cur.rowcount)
