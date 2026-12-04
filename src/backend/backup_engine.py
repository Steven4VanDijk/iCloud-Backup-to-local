"""Direct iCloud Photos & Videos backup engine built on pyicloud_ipd and icloudpd."""

from __future__ import annotations

import atexit
import base64
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import datetime
import fnmatch
import hashlib
import itertools
import json
import logging
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import requests
from requests.adapters import HTTPAdapter
from requests.exceptions import ChunkedEncodingError
from requests.exceptions import ConnectionError as RequestsConnectionError
from tzlocal import get_localzone

from icloudpd import download as icloudpd_download
from icloudpd import exif_datetime
from icloudpd.filename_policies import create_filename_builder
from icloudpd.paths import clean_filename, local_download_path, remove_unicode_chars
from icloudpd.string_helpers import parse_timestamp_or_timedelta
from icloudpd.xmp_sidecar import generate_xmp_file
from pyicloud_ipd.asset_version import add_suffix_to_filename, calculate_version_filename
from pyicloud_ipd.base import PyiCloudService
from pyicloud_ipd.exceptions import (
    PyiCloudAPIResponseException,
    PyiCloudConnectionErrorException,
    PyiCloudException,
    PyiCloudFailedLoginException,
    PyiCloudFailedMFAException,
)
from pyicloud_ipd.file_match import FileMatchPolicy
from pyicloud_ipd.item_type import AssetItemType
from pyicloud_ipd.raw_policy import RawTreatmentPolicy
from pyicloud_ipd.services.photos import PhotoAlbum, PhotoAsset, PhotoLibrary
from pyicloud_ipd.utils import (
    disambiguate_filenames,
    get_password_from_keyring,
    size_to_suffix,
    store_password_in_keyring,
)
from pyicloud_ipd.version_size import AssetVersionSize, LivePhotoVersionSize, VersionSize

from .scheduler import send_macos_notification
from .state_db import StateDB, normalize_target_root
from .storage import auto_tune_drive, check_mount_intact, inspect_storage_path
from .telemetry import TelemetryTracker


LOGGER = logging.getLogger("icloudvault.engine")
LOGGER.setLevel(logging.INFO)

CHUNK_SIZE = 262144
SPACE_SAFETY_BUFFER_BYTES = 256 * 1024 * 1024


def _lp_suffix_generator(filename: str) -> str:
    name, ext = os.path.splitext(filename)
    if not ext:
        return filename
    return name + ("_HEVC.MOV" if ext.lower() == ".heic" else ".MOV")


def _lp_original_generator(filename: str) -> str:
    name, _ = os.path.splitext(filename)
    return f"{name}.MOV"


def _resolve_size_enum(size_str: str) -> AssetVersionSize:
    mapping = {
        "original": AssetVersionSize.ORIGINAL,
        "medium": AssetVersionSize.MEDIUM,
        "thumb": AssetVersionSize.THUMB,
        "adjusted": AssetVersionSize.ADJUSTED,
        "alternative": AssetVersionSize.ALTERNATIVE,
    }
    return mapping.get(size_str, AssetVersionSize.ORIGINAL)


def _resolve_lp_size_enum(size_str: str) -> LivePhotoVersionSize:
    mapping = {
        "original": LivePhotoVersionSize.ORIGINAL,
        "medium": LivePhotoVersionSize.MEDIUM,
        "thumb": LivePhotoVersionSize.THUMB,
    }
    return mapping.get(size_str, LivePhotoVersionSize.ORIGINAL)


def _resolve_raw_policy(raw_str: str) -> RawTreatmentPolicy:
    mapping = {
        "as-is": RawTreatmentPolicy.AS_IS,
        "original": RawTreatmentPolicy.AS_ORIGINAL,
        "alternative": RawTreatmentPolicy.AS_ALTERNATIVE,
    }
    return mapping.get(raw_str, RawTreatmentPolicy.AS_IS)


def _format_relative_dir(
    folder_structure: str,
    created_date: datetime.datetime,
    album_name: str,
) -> str:
    fmt = (folder_structure or "{:%Y/%m/%d}").strip()
    if fmt.lower() == "none":
        return ""
    safe_album = clean_filename(album_name) if album_name else "All Photos"
    if "{album}" in fmt:
        fmt = fmt.replace("{album}", safe_album)
    try:
        return fmt.format(created_date)
    except (ValueError, KeyError, IndexError):
        return f"{created_date:%Y/%m/%d}"


def _parse_date_filter(raw: str) -> Optional[datetime.datetime]:
    text = (raw or "").strip()
    if not text:
        return None
    parsed = parse_timestamp_or_timedelta(text)
    if isinstance(parsed, datetime.timedelta):
        dt = datetime.datetime.now(datetime.timezone.utc) - parsed
        return dt
    if isinstance(parsed, datetime.datetime):
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=get_localzone())
        return parsed
    return None


def _matches_exclude(filename: str, patterns_raw: str) -> bool:
    if not patterns_raw:
        return False
    lower_name = filename.lower()
    for pat in [p.strip() for p in patterns_raw.replace("\n", ",").split(",") if p.strip()]:
        if fnmatch.fnmatch(lower_name, pat.lower()):
            return True
    return False


class TokenBucketLimiter:
    """Thread-safe token bucket rate limiter (bytes/sec, 0 = unlimited)."""

    def __init__(self, mbps: float) -> None:
        self._lock = threading.Lock()
        self.set_limit_mbps(mbps)
        self._tokens = 0.0
        self._last = time.monotonic()

    def set_limit_mbps(self, mbps: float) -> None:
        with self._lock:
            self.mbps = max(0.0, float(mbps or 0.0))
            self.rate_bps = self.mbps * 125_000.0

    def consume(self, num_bytes: int, cancel_event: threading.Event, pause_event: threading.Event) -> None:
        if self.rate_bps <= 0 or num_bytes <= 0:
            return
        while True:
            if cancel_event.is_set():
                return
            while pause_event.is_set() and not cancel_event.is_set():
                time.sleep(0.1)
                with self._lock:
                    self._last = time.monotonic()
            with self._lock:
                if self.rate_bps <= 0:
                    return
                now = time.monotonic()
                elapsed = max(0.0, now - self._last)
                self._last = now
                self._tokens = min(self.rate_bps * 0.5, self._tokens + elapsed * self.rate_bps)
                if self._tokens >= num_bytes:
                    self._tokens -= num_bytes
                    return
                needed = (num_bytes - self._tokens) / self.rate_bps
            time.sleep(min(0.08, max(0.005, needed)))


class AuthRateLimiter:
    """Protects sign-in and 2FA endpoints from automated brute-force guessing."""

    def __init__(self, max_failures: int = 5, cooldown_seconds: float = 60.0) -> None:
        self._lock = threading.Lock()
        self._failures = 0
        self._locked_until = 0.0
        self.max_failures = max_failures
        self.cooldown_seconds = cooldown_seconds

    def check_allowed(self) -> Optional[float]:
        with self._lock:
            now = time.monotonic()
            if now < self._locked_until:
                return round(self._locked_until - now, 1)
            return None

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.max_failures:
                self._locked_until = time.monotonic() + self.cooldown_seconds
                self._failures = 0

    def reset(self) -> None:
        with self._lock:
            self._failures = 0
            self._locked_until = 0.0


class BackupEngine:
    """Coordinates iCloud authentication, pre-flight dry runs, live backups, and retries."""

    def __init__(self, db: StateDB, telemetry: TelemetryTracker) -> None:
        self.db = db
        self.telemetry = telemetry
        self._auth_lock = threading.RLock()
        self._sessions: Dict[int, PyiCloudService] = {}
        self._runtime_cookie_dirs: Dict[int, Path] = {}
        self._pending_mfa: Dict[int, Dict[str, Any]] = {}
        self._auth_limiter = AuthRateLimiter()

        self._worker_lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._mount_check_lock = threading.Lock()
        self._last_mount_ok_ts = 0.0
        self._thread_local = threading.local()
        self._db_batch_lock = threading.Lock()
        self._db_batch: List[Dict[str, Any]] = []
        self._worker_thread: Optional[threading.Thread] = None
        self._cancel_event = threading.Event()
        self._pause_event = threading.Event()
        self._caffeinate_proc: Optional[subprocess.Popen[bytes]] = None
        self._rate_limiter = TokenBucketLimiter(0.0)

        self._cached_plan: Optional[Dict[str, Any]] = None
        atexit.register(self.cleanup_sessions)

    def cleanup_sessions(self) -> None:
        """Seal any active cookie files back to AES-256-GCM vault and shred plaintext temp dirs."""
        with self._auth_lock:
            for aid, rdir in list(self._runtime_cookie_dirs.items()):
                acct = self.db.get_account(aid)
                if acct and rdir.is_dir():
                    # Copy-encrypt without deleting before wiping whole rdir
                    try:
                        for entry in rdir.iterdir():
                            if entry.is_file():
                                self.db.vault.seal_cookie_dir(Path(acct["cookie_dir"]), rdir)
                                break
                    except Exception:
                        pass
                self.db.vault.wipe_runtime_dir(rdir)
            self._runtime_cookie_dirs.clear()

    def _seal_cookies_snapshot(self, acct: Dict[str, Any], runtime_dir: Path) -> None:
        """Encrypt current runtime cookies into persistent .vault files while session remains active."""
        sealed_dir = Path(acct["cookie_dir"])
        sealed_dir.mkdir(parents=True, exist_ok=True)
        if not runtime_dir.is_dir():
            return
        from .crypto_vault import aes_gcm_encrypt, enforce_private_permissions

        enforce_private_permissions(sealed_dir, is_dir=True)
        for entry in runtime_dir.iterdir():
            if not entry.is_file():
                continue
            enc = aes_gcm_encrypt(self.db.vault._key, entry.read_bytes(), entry.name.encode("utf-8"))
            out = sealed_dir / f"{entry.name}.vault"
            out.write_bytes(enc)
            enforce_private_permissions(out, is_dir=False)

    # ------------------------------------------------------------------
    # Authentication & Session Management
    # ------------------------------------------------------------------
    def _build_mfa_payload(self, account_id: int, icloud: PyiCloudService, error: str = "") -> Dict[str, Any]:
        devices_payload: List[Dict[str, Any]] = []
        mode = "2fa"
        if icloud.requires_2fa:
            try:
                trusted = icloud.get_trusted_phone_numbers()
                for d in trusted:
                    devices_payload.append(
                        {"id": getattr(d, "id", ""), "label": getattr(d, "obfuscated_number", "Trusted Phone")}
                    )
            except Exception:
                pass
            if not devices_payload:
                try:
                    sec = icloud.get_security_key_challenge()
                    if sec:
                        mode = "security_key"
                except Exception:
                    pass
        elif icloud.requires_2sa:
            mode = "2sa"
            for idx, d in enumerate(getattr(icloud, "trusted_devices", [])):
                label = d.get("deviceName") or f"SMS to {d.get('phoneNumber', 'device')}"
                devices_payload.append({"id": idx, "label": label})

        payload = {
            "account_id": account_id,
            "requires_mfa": True,
            "mfa_mode": mode,
            "devices": devices_payload,
            "error": error,
        }
        self._pending_mfa[account_id] = payload
        return payload

    def get_auth_status(self, account_id: Optional[int] = None) -> Dict[str, Any]:
        acct = self.db.get_account(account_id) if account_id else self.db.get_active_account()
        if not acct:
            return {"authenticated": False, "has_account": False, "requires_mfa": False}
        aid = acct["id"]
        with self._auth_lock:
            icloud = self._sessions.get(aid)
            pending = self._pending_mfa.get(aid)
            has_keychain = False
            try:
                has_keychain = bool(get_password_from_keyring(acct["apple_id"]))
            except Exception:
                pass
            cookie_files = list(Path(acct["cookie_dir"]).glob("*")) if os.path.isdir(acct["cookie_dir"]) else []
            return {
                "has_account": True,
                "account": acct,
                "authenticated": bool(icloud and not icloud.requires_2fa and not icloud.requires_2sa),
                "requires_mfa": bool(pending),
                "mfa": pending,
                "has_keychain_password": has_keychain,
                "has_saved_cookies": len(cookie_files) > 0,
            }

    def authenticate_account(
        self,
        apple_id: str,
        password: Optional[str] = None,
        domain: str = "com",
        adp_web_access: bool = False,
        save_in_keychain: bool = True,
        label: str = "",
        bandwidth_limit_mbps: float = 0.0,
        default_library: str = "PrimarySync",
    ) -> Dict[str, Any]:
        wait_s = self._auth_limiter.check_allowed()
        if wait_s is not None:
            return {
                "authenticated": False,
                "error": f"Too many failed attempts. Try again in {int(wait_s)}s.",
            }

        acct = self.db.upsert_account(
            apple_id=apple_id,
            label=label,
            domain=domain,
            adp_web_access=adp_web_access,
            save_in_keychain=save_in_keychain,
            default_library=default_library,
            bandwidth_limit_mbps=bandwidth_limit_mbps,
            set_active=True,
        )
        aid = acct["id"]

        def _pw_provider() -> str | None:
            if password:
                return password
            try:
                return get_password_from_keyring(acct["apple_id"])
            except Exception:
                return None

        if not _pw_provider():
            cookie_dir = Path(acct["cookie_dir"])
            if not any(cookie_dir.glob("*")):
                return {
                    "authenticated": False,
                    "needs_password": True,
                    "account": acct,
                    "error": "Please enter your Apple ID password to sign in.",
                }

        with self._auth_lock:
            old_runtime = self._runtime_cookie_dirs.pop(aid, None)
            if old_runtime is not None:
                self.db.vault.wipe_runtime_dir(old_runtime)
            runtime_dir = self.db.vault.unseal_to_runtime_dir(Path(acct["cookie_dir"]))
            self._runtime_cookie_dirs[aid] = runtime_dir

            try:
                icloud = PyiCloudService(
                    acct["domain"],
                    acct["apple_id"],
                    _pw_provider,
                    cookie_directory=str(runtime_dir),
                    ignore_indexing_state=False,
                )
            except PyiCloudFailedLoginException as exc:
                self._auth_limiter.record_failure()
                return {
                    "authenticated": False,
                    "needs_password": True,
                    "account": acct,
                    "error": f"Sign-in failed: {exc}",
                }
            except PyiCloudException as exc:
                return {
                    "authenticated": False,
                    "account": acct,
                    "error": f"iCloud error: {exc}",
                }

            if password and save_in_keychain:
                try:
                    store_password_in_keyring(acct["apple_id"], password)
                except Exception as exc:
                    self.telemetry.log("warn", f"Could not store password in macOS Keychain: {exc}")

            self._auth_limiter.reset()
            self._sessions[aid] = icloud
            self._seal_cookies_snapshot(acct, runtime_dir)

            if icloud.requires_2fa:
                try:
                    icloud.trigger_push_notification()
                except Exception:
                    pass
                mfa_payload = self._build_mfa_payload(aid, icloud)
                return {"authenticated": False, "account": acct, **mfa_payload}

            if icloud.requires_2sa:
                mfa_payload = self._build_mfa_payload(aid, icloud)
                return {"authenticated": False, "account": acct, **mfa_payload}

            if adp_web_access:
                try:
                    icloud.request_pcs_consent("photos")
                except Exception as exc:
                    self.telemetry.log("warn", f"ADP consent check returned: {exc}")

            self._pending_mfa.pop(aid, None)
            self.db.mark_account_authenticated(aid)
            self.telemetry.log("info", f"Signed in to iCloud ({acct['label'] or 'profile'})")
            return {
                "authenticated": True,
                "requires_mfa": False,
                "account": self.db.get_account(aid),
            }

    def send_mfa_sms(self, account_id: int, device_id: Any) -> Dict[str, Any]:
        with self._auth_lock:
            icloud = self._sessions.get(account_id)
            if not icloud:
                return {"ok": False, "error": "No active sign-in session."}
            if icloud.requires_2fa:
                ok = icloud.send_2fa_code_sms(int(device_id))
                return {"ok": bool(ok), "error": "" if ok else "Failed to send 2FA SMS code."}
            if icloud.requires_2sa:
                devices = list(getattr(icloud, "trusted_devices", []) or [])
                idx = int(device_id)
                if not devices or idx < 0 or idx >= len(devices):
                    return {"ok": False, "error": "Trusted 2SA device not found."}
                ok = icloud.send_verification_code(devices[idx])
                return {"ok": bool(ok), "error": "" if ok else "Failed to send SMS code."}
            return {"ok": False, "error": "MFA is not currently required."}

    def verify_mfa_code(
        self, account_id: int, code: str, sms_device_id: Any = None
    ) -> Dict[str, Any]:
        wait_s = self._auth_limiter.check_allowed()
        if wait_s is not None:
            return {
                "authenticated": False,
                "requires_mfa": True,
                "error": f"Too many failed attempts. Try again in {int(wait_s)}s.",
            }
        acct = self.db.get_account(account_id)
        if not acct:
            return {"authenticated": False, "error": "Account not found."}
        clean_code = "".join(c for c in (code or "") if c.isdigit())
        if len(clean_code) != 6:
            return {"authenticated": False, "requires_mfa": True, "error": "Please enter the 6-digit verification code."}

        with self._auth_lock:
            icloud = self._sessions.get(account_id)
            if not icloud:
                return {"authenticated": False, "error": "Session expired; please sign in again."}
            try:
                if icloud.requires_2fa:
                    if sms_device_id not in (None, ""):
                        verified = icloud.validate_2fa_code_sms(int(sms_device_id), clean_code)
                    else:
                        verified = icloud.validate_2fa_code(clean_code)
                elif icloud.requires_2sa:
                    devices = list(getattr(icloud, "trusted_devices", []) or [])
                    idx = int(sms_device_id or 0)
                    if not devices or idx < 0 or idx >= len(devices):
                        return {
                            "authenticated": False,
                            "requires_mfa": True,
                            "error": "No trusted 2SA device available for verification.",
                        }
                    verified = icloud.validate_verification_code(devices[idx], clean_code)
                else:
                    verified = True
            except PyiCloudFailedMFAException as exc:
                verified = False
                err = str(exc)
            except Exception as exc:
                verified = False
                err = str(exc)
            else:
                err = "Invalid or expired verification code."

            if not verified:
                self._auth_limiter.record_failure()
                mfa_payload = self._build_mfa_payload(account_id, icloud, error=err)
                return {"authenticated": False, "account": acct, **mfa_payload}

            self._auth_limiter.reset()
            rdir = self._runtime_cookie_dirs.get(account_id)
            if rdir:
                self._seal_cookies_snapshot(acct, rdir)

            if acct["adp_web_access"]:
                try:
                    icloud.request_pcs_consent("photos")
                except Exception as exc:
                    self.telemetry.log("warn", f"ADP consent request notice: {exc}")

            self._pending_mfa.pop(account_id, None)
            self.db.mark_account_authenticated(account_id)
            self.telemetry.log("info", f"2FA verified for {acct['label'] or 'profile'}")
            return {
                "authenticated": True,
                "requires_mfa": False,
                "account": self.db.get_account(account_id),
            }

    def _ensure_icloud_session(self, account_id: Optional[int] = None) -> Tuple[Dict[str, Any], PyiCloudService]:
        acct = self.db.get_account(account_id) if account_id else self.db.get_active_account()
        if not acct:
            raise RuntimeError("No iCloud account configured. Please sign in under iCloud Account.")
        aid = acct["id"]
        with self._auth_lock:
            icloud = self._sessions.get(aid)
            if icloud is None:
                res = self.authenticate_account(
                    apple_id=acct["apple_id"],
                    password=None,
                    domain=acct["domain"],
                    adp_web_access=bool(acct["adp_web_access"]),
                    save_in_keychain=bool(acct["save_in_keychain"]),
                    label=acct["label"],
                    bandwidth_limit_mbps=acct["bandwidth_limit_mbps"],
                    default_library=acct["default_library"],
                )
                if not res.get("authenticated"):
                    raise RuntimeError(res.get("error") or "iCloud authentication or 2FA required.")
                icloud = self._sessions[aid]
            if icloud.requires_2fa or icloud.requires_2sa:
                raise RuntimeError("Two-factor authentication code is required before accessing iCloud Photos.")
            return acct, icloud

    def list_libraries_and_albums(self, account_id: Optional[int] = None) -> Dict[str, Any]:
        acct, icloud = self._ensure_icloud_session(account_id)
        libs: List[Dict[str, Any]] = []
        albums_by_lib: Dict[str, List[str]] = {}

        priv = icloud.photos.private_libraries or {"PrimarySync": icloud.photos}
        for name, lib_obj in priv.items():
            try:
                cnt = len(lib_obj.all)
            except Exception:
                cnt = None
            libs.append({"name": name, "type": "private", "count": cnt})
            try:
                albums_by_lib[name] = sorted(list(lib_obj.albums.keys()))
            except Exception:
                albums_by_lib[name] = []

        try:
            shared = icloud.photos.shared_libraries or {}
            for name, lib_obj in shared.items():
                try:
                    cnt = len(lib_obj.all)
                except Exception:
                    cnt = None
                libs.append({"name": name, "type": "shared", "count": cnt})
                albums_by_lib[name] = []
        except Exception:
            pass

        return {
            "account_id": acct["id"],
            "libraries": libs,
            "albums": albums_by_lib,
        }

    # ------------------------------------------------------------------
    # Asset Filtering, Path Resolution & Pre-Flight Scan
    # ------------------------------------------------------------------
    def _select_library_and_album(
        self, icloud: PyiCloudService, library_name: str, album_name: str
    ) -> Tuple[PhotoLibrary, PhotoAlbum]:
        lib_key = library_name or "PrimarySync"
        if lib_key == "__ALL__":
            lib_key = "PrimarySync"
        if lib_key in icloud.photos.private_libraries:
            lib = icloud.photos.private_libraries[lib_key]
        elif lib_key in icloud.photos.shared_libraries:
            lib = icloud.photos.shared_libraries[lib_key]
        else:
            lib = icloud.photos

        if album_name:
            albums = lib.albums
            if album_name not in albums:
                raise RuntimeError(f"Album '{album_name}' was not found in library '{lib_key}'.")
            return lib, albums[album_name]
        return lib, lib.all

    def _select_libraries_and_albums(
        self, icloud: PyiCloudService, library_name: str, album_name: str
    ) -> List[Tuple[str, PhotoLibrary, PhotoAlbum]]:
        lib_key = (library_name or "__ALL__").strip()
        if lib_key != "__ALL__" or album_name:
            lib, alb = self._select_library_and_album(icloud, lib_key, album_name)
            display_key = "PrimarySync" if lib_key == "__ALL__" else lib_key
            return [(display_key, lib, alb)]

        selected: List[Tuple[str, PhotoLibrary, PhotoAlbum]] = []
        seen_names: set[str] = set()
        priv = icloud.photos.private_libraries or {"PrimarySync": icloud.photos}
        for name, lib in priv.items():
            if name not in seen_names:
                seen_names.add(name)
                selected.append((name, lib, lib.all))
        try:
            shared = icloud.photos.shared_libraries or {}
            for name, lib in shared.items():
                if name not in seen_names:
                    seen_names.add(name)
                    selected.append((name, lib, lib.all))
        except Exception:
            pass
        return selected

    def _prepare_scan_context(
        self,
        acct: Dict[str, Any],
        icloud: PyiCloudService,
        settings: Dict[str, Any],
    ) -> Dict[str, Any]:
        target_dir = normalize_target_root(settings["target_dir"])
        album_name = (settings.get("album") or "").strip()
        library_name = (settings.get("library") or acct.get("default_library") or "__ALL__").strip()
        lib_sources = self._select_libraries_and_albums(icloud, library_name, album_name)

        size_enum = _resolve_size_enum(settings.get("size", "original"))
        lp_size_enum = _resolve_lp_size_enum(settings.get("live_photo_size", "original"))
        raw_policy = _resolve_raw_policy(settings.get("raw_policy", "as-is"))
        lp_generator = (
            _lp_original_generator
            if settings.get("live_photo_mov_policy") == "original"
            else _lp_suffix_generator
        )
        cleaner = (lambda s: s) if settings.get("keep_unicode", True) else remove_unicode_chars
        filename_builder = create_filename_builder(FileMatchPolicy.NAME_SIZE_DEDUP_WITH_SUFFIX, cleaner)
        folder_structure = settings.get("folder_structure", "{:%Y/%m/%d}")
        set_exif = bool(settings.get("set_exif_datetime", True))

        include_photos = bool(settings.get("include_photos", True))
        include_videos = bool(settings.get("include_videos", True))
        include_live = bool(settings.get("include_live_photos", True))
        include_screenshots = bool(settings.get("include_screenshots", True))
        created_after = _parse_date_filter(settings.get("created_after", ""))
        created_before = _parse_date_filter(settings.get("created_before", ""))
        exclude_patterns = settings.get("exclude_patterns", "")
        recent_limit = int(settings.get("recent_limit") or 0)
        until_found = int(settings.get("until_found") or 0)

        album_total = 0
        libraries_breakdown: List[Dict[str, Any]] = []
        for lib_label, _lib_obj, src_album in lib_sources:
            try:
                cnt = len(src_album)
            except Exception:
                cnt = 0
            album_total += cnt
            libraries_breakdown.append({"name": lib_label, "count": cnt})

        if library_name != "__ALL__":
            try:
                shared_libs = icloud.photos.shared_libraries or {}
                if shared_libs:
                    shared_total = sum(len(sl.all) for sl in shared_libs.values())
                    if shared_total > 0:
                        self.telemetry.log(
                            "warn",
                            f"Shared Photo Library has {shared_total} additional items. Switch Library Scope to 'All Libraries (Personal + Shared)' in Filters & Organization to include them.",
                        )
            except Exception:
                pass

        lib_desc = ", ".join(f"{b['name']} ({b['count']})" for b in libraries_breakdown)
        return {
            "account_id": acct["id"],
            "target_dir": target_dir,
            "album_name": album_name,
            "library_name": library_name,
            "lib_sources": lib_sources,
            "lib_desc": lib_desc,
            "album_total": album_total,
            "libraries_breakdown": libraries_breakdown,
            "size_enum": size_enum,
            "lp_size_enum": lp_size_enum,
            "raw_policy": raw_policy,
            "lp_generator": lp_generator,
            "filename_builder": filename_builder,
            "folder_structure": folder_structure,
            "set_exif": set_exif,
            "include_photos": include_photos,
            "include_videos": include_videos,
            "include_live": include_live,
            "include_screenshots": include_screenshots,
            "created_after": created_after,
            "created_before": created_before,
            "exclude_patterns": exclude_patterns,
            "recent_limit": recent_limit,
            "until_found": until_found,
        }

    @staticmethod
    def _empty_scan_counts() -> Dict[str, int]:
        return {
            "total_assets": 0,
            "photo_count": 0,
            "video_count": 0,
            "live_photo_count": 0,
            "screenshot_count": 0,
            "already_backed_up_count": 0,
            "already_backed_up_bytes": 0,
            "to_download_count": 0,
            "to_download_bytes": 0,
            "skipped_unreadable_count": 0,
        }

    def _inspect_photo_asset(
        self,
        ctx: Dict[str, Any],
        photo: PhotoAsset,
        source_album: Any,
        lib_rank: int,
        dir_cache: Optional[Dict[str, Tuple[Dict[str, int], Dict[str, int]]]],
    ) -> Dict[str, Any]:
        """Evaluate filters, resolve local paths via scandir cache, and return tasks or existing DB rows."""
        try:
            created_local = photo.created.astimezone(get_localzone())
        except (ValueError, OSError):
            created_local = photo.created

        created_after = ctx["created_after"]
        created_before = ctx["created_before"]
        if created_after and created_local < created_after:
            return {"matched": False, "unreadable": False}
        if created_before and created_local > created_before:
            return {"matched": False, "unreadable": False}
        if photo.is_screenshot and not ctx["include_screenshots"]:
            return {"matched": False, "unreadable": False}
        is_movie = photo.item_type == AssetItemType.MOVIE
        if is_movie and not ctx["include_videos"]:
            return {"matched": False, "unreadable": False}
        if not is_movie and not ctx["include_photos"]:
            return {"matched": False, "unreadable": False}

        base_filename = ctx["filename_builder"](photo)
        if _matches_exclude(base_filename, ctx["exclude_patterns"]):
            return {"matched": False, "unreadable": False}

        size_enum = ctx["size_enum"]
        raw_policy = ctx["raw_policy"]
        lp_generator = ctx["lp_generator"]
        try:
            versions, filename_overrides = disambiguate_filenames(
                photo.versions_with_raw_policy(raw_policy),
                [size_enum],
                photo,
                lp_generator,
                base_filename,
            )
        except KeyError:
            return {"matched": False, "unreadable": True}

        target_dir = ctx["target_dir"]
        album_name = ctx["album_name"]
        date_rel = _format_relative_dir(ctx["folder_structure"], created_local, album_name)
        download_dir = (
            os.path.normpath(os.path.join(target_dir, date_rel)) if date_rel else os.path.normpath(target_dir)
        )

        chosen_size = size_enum
        if chosen_size not in versions and chosen_size != AssetVersionSize.ORIGINAL:
            if AssetVersionSize.ORIGINAL in versions:
                chosen_size = AssetVersionSize.ORIGINAL
        if chosen_size not in versions:
            return {"matched": False, "unreadable": True}

        version = versions[chosen_size]
        filename = calculate_version_filename(
            base_filename,
            version,
            chosen_size,
            lp_generator,
            photo.item_type,
            filename_overrides.get(chosen_size),
        )
        full_path = local_download_path(filename, download_dir)
        set_exif = ctx["set_exif"]
        exists_on_disk, resolved_path = self._check_existing_local(
            full_path,
            version.size,
            created_local,
            set_exif,
            chosen_size == AssetVersionSize.ORIGINAL,
            dir_cache=dir_cache,
        )
        rel_path = os.path.relpath(resolved_path, target_dir)
        media_type = "video" if is_movie else "photo"

        existing_count = 0
        existing_bytes = 0
        existing_db_rows: List[Dict[str, Any]] = []
        new_tasks: List[Dict[str, Any]] = []
        new_bytes = 0
        asset_all_present = exists_on_disk
        now_ts = time.time()

        if exists_on_disk:
            sz = int(version.size or 0)
            existing_count += 1
            existing_bytes += sz
            existing_db_rows.append(
                {
                    "account_id": ctx["account_id"],
                    "asset_id": photo.id,
                    "version_key": chosen_size.value,
                    "filename": os.path.basename(resolved_path),
                    "rel_path": rel_path,
                    "full_path": resolved_path,
                    "target_root": target_dir,
                    "size_bytes": sz,
                    "checksum_b64": str(version.checksum or ""),
                    "media_type": media_type,
                    "is_screenshot": photo.is_screenshot,
                    "is_live_photo": False,
                    "album_name": album_name,
                    "created_ts": created_local.timestamp(),
                    "status": "downloaded",
                }
            )
        else:
            sz = int(version.size or 0)
            new_bytes += sz
            new_tasks.append(
                {
                    "photo": photo,
                    "version": version,
                    "version_key": chosen_size.value,
                    "size_enum": chosen_size,
                    "asset_rank": lib_rank - 1,
                    "source_album": source_album,
                    "fetched_at": now_ts,
                    "download_path": resolved_path,
                    "rel_path": rel_path,
                    "target_root": target_dir,
                    "filename": os.path.basename(resolved_path),
                    "created_local": created_local,
                    "media_type": media_type,
                    "is_screenshot": photo.is_screenshot,
                    "is_live_photo": False,
                    "album_name": album_name,
                }
            )

        live_photo_inc = 0
        if ctx["include_live"]:
            raw_versions = photo.versions_with_raw_policy(raw_policy)
            lp_size_enum = ctx["lp_size_enum"]
            if lp_size_enum in raw_versions:
                live_photo_inc = 1
                lp_ver = raw_versions[lp_size_enum]
                lp_name = calculate_version_filename(
                    base_filename, lp_ver, lp_size_enum, lp_generator, photo.item_type
                )
                if lp_size_enum != LivePhotoVersionSize.ORIGINAL:
                    lp_name = add_suffix_to_filename(size_to_suffix(lp_size_enum), lp_name)
                lp_path = os.path.join(download_dir, lp_name)
                lp_exists, lp_resolved = self._check_existing_local(
                    lp_path,
                    lp_ver.size,
                    created_local,
                    False,
                    False,
                    dir_cache=dir_cache,
                )
                lp_rel = os.path.relpath(lp_resolved, target_dir)
                lp_sz = int(lp_ver.size or 0)
                if lp_exists:
                    existing_count += 1
                    existing_bytes += lp_sz
                else:
                    asset_all_present = False
                    new_bytes += lp_sz
                    new_tasks.append(
                        {
                            "photo": photo,
                            "version": lp_ver,
                            "version_key": f"live_{lp_size_enum.value}",
                            "size_enum": lp_size_enum,
                            "asset_rank": lib_rank - 1,
                            "source_album": source_album,
                            "fetched_at": now_ts,
                            "download_path": lp_resolved,
                            "rel_path": lp_rel,
                            "target_root": target_dir,
                            "filename": os.path.basename(lp_resolved),
                            "created_local": created_local,
                            "media_type": "live_video",
                            "is_screenshot": False,
                            "is_live_photo": True,
                            "album_name": album_name,
                        }
                    )

        return {
            "matched": True,
            "unreadable": False,
            "is_movie": is_movie,
            "is_screenshot": photo.is_screenshot,
            "live_photo_inc": live_photo_inc,
            "existing_count": existing_count,
            "existing_bytes": existing_bytes,
            "existing_db_rows": existing_db_rows,
            "new_tasks": new_tasks,
            "new_bytes": new_bytes,
            "asset_all_present": asset_all_present,
        }

    @staticmethod
    def _accumulate_inspection_counts(counts: Dict[str, int], res: Dict[str, Any]) -> None:
        if not res["matched"]:
            if res["unreadable"]:
                counts["skipped_unreadable_count"] += 1
            return
        counts["total_assets"] += 1
        if res["is_movie"]:
            counts["video_count"] += 1
        else:
            counts["photo_count"] += 1
        if res["is_screenshot"]:
            counts["screenshot_count"] += 1
        counts["live_photo_count"] += res["live_photo_inc"]
        counts["already_backed_up_count"] += res["existing_count"]
        counts["already_backed_up_bytes"] += res["existing_bytes"]
        counts["to_download_count"] += len(res["new_tasks"])
        counts["to_download_bytes"] += res["new_bytes"]

    def _build_scan_summary(
        self,
        target_dir: str,
        counts: Dict[str, int],
        libraries_breakdown: List[Dict[str, Any]],
        preview_items: List[Dict[str, Any]],
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        storage = inspect_storage_path(target_dir)
        drive_total = storage["total_bytes"]
        drive_free = storage["free_bytes"]
        drive_used = storage["used_bytes"]
        needed = counts["to_download_bytes"]
        enough_space = drive_free >= (needed + SPACE_SAFETY_BUFFER_BYTES) if needed > 0 else True
        projected_used_pct = (
            round(min(100.0, ((drive_used + needed) / drive_total) * 100.0), 2)
            if drive_total > 0
            else 0.0
        )
        summary = {
            **counts,
            "libraries_breakdown": libraries_breakdown,
            "target_dir": target_dir,
            "volume_name": storage["volume_name"],
            "drive_total_bytes": drive_total,
            "drive_free_bytes": drive_free,
            "drive_used_percent": storage["used_percent"],
            "projected_used_percent": projected_used_pct,
            "enough_space": enough_space,
            "shortfall_bytes": max(0, (needed + SPACE_SAFETY_BUFFER_BYTES) - drive_free) if not enough_space else 0,
            "preview_items": preview_items,
            "scanned_at": time.time(),
        }
        return summary, storage

    def _plan_assets(
        self,
        acct: Dict[str, Any],
        icloud: PyiCloudService,
        settings: Dict[str, Any],
        limit_preview: int = 200,
    ) -> Dict[str, Any]:
        ctx = self._prepare_scan_context(acct, icloud, settings)
        target_dir = ctx["target_dir"]
        album_name = ctx["album_name"]
        recent_limit = ctx["recent_limit"]
        until_found = ctx["until_found"]

        self.telemetry.total_items = ctx["album_total"]
        self.telemetry.log("info", f"Scanning iCloud: {ctx['lib_desc']}{f' / {album_name}' if album_name else ''}...")

        tasks: List[Dict[str, Any]] = []
        preview_items: List[Dict[str, Any]] = []
        existing_db_batch: List[Dict[str, Any]] = []
        dir_cache: Dict[str, Tuple[Dict[str, int], Dict[str, int]]] = {}
        seen_count = 0
        consecutive_existing = 0
        counts = self._empty_scan_counts()

        for _lib_label, _lib_obj, source_album in ctx["lib_sources"]:
            if self._cancel_event.is_set():
                break
            if recent_limit > 0 and seen_count >= recent_limit:
                break
            lib_rank = 0
            for photo in source_album:
                if self._cancel_event.is_set():
                    break
                seen_count += 1
                lib_rank += 1
                if recent_limit > 0 and seen_count > recent_limit:
                    break

                res = self._inspect_photo_asset(ctx, photo, source_album, lib_rank, dir_cache)
                self._accumulate_inspection_counts(counts, res)
                if not res["matched"]:
                    continue

                if res["existing_db_rows"]:
                    existing_db_batch.extend(res["existing_db_rows"])
                    if len(existing_db_batch) >= 500:
                        self.db.upsert_synced_items_batch(existing_db_batch)
                        existing_db_batch.clear()

                for task in res["new_tasks"]:
                    tasks.append(task)
                    if len(preview_items) < limit_preview:
                        preview_items.append(
                            {
                                "filename": task["filename"],
                                "rel_path": task["rel_path"],
                                "size_bytes": int(task["version"].size or 0),
                                "media_type": task["media_type"],
                                "created_ts": task["created_local"].timestamp(),
                            }
                        )

                if res["asset_all_present"]:
                    consecutive_existing += 1
                    if until_found > 0 and consecutive_existing >= until_found:
                        self.telemetry.log("info", f"Incremental stop after {until_found} consecutive existing assets.")
                        break
                else:
                    consecutive_existing = 0

                if seen_count % 50 == 0:
                    self.telemetry.phase_detail = f"Scanned {seen_count} iCloud items ({counts['to_download_count']} queued)..."

        if existing_db_batch:
            self.db.upsert_synced_items_batch(existing_db_batch)
            existing_db_batch.clear()

        summary, storage = self._build_scan_summary(
            target_dir, counts, ctx["libraries_breakdown"], preview_items
        )
        lib_sources = ctx["lib_sources"]
        return {
            "account_id": acct["id"],
            "icloud": icloud,
            "settings": settings,
            "raw_policy": ctx["raw_policy"],
            "source_album": lib_sources[0][2] if lib_sources else None,
            "storage": storage,
            "summary": summary,
            "tasks": tasks,
        }

    def _lookup_cached_file(
        self,
        path: str,
        dir_cache: Optional[Dict[str, Tuple[Dict[str, int], Dict[str, int]]]],
    ) -> Tuple[bool, int]:
        """Return (exists, size_bytes) using per-directory os.scandir cache when provided."""
        if dir_cache is None:
            if not os.path.isfile(path):
                return False, 0
            try:
                return True, os.stat(path).st_size
            except OSError:
                return False, 0

        dir_path = os.path.dirname(path) or "."
        base = os.path.basename(path)
        cached = dir_cache.get(dir_path)
        if cached is None:
            exact: Dict[str, int] = {}
            lower: Dict[str, int] = {}
            try:
                with os.scandir(dir_path) as it:
                    for entry in it:
                        try:
                            if entry.is_file(follow_symlinks=True):
                                st_size = entry.stat(follow_symlinks=True).st_size
                                exact[entry.name] = st_size
                                lower.setdefault(entry.name.lower(), st_size)
                        except OSError:
                            pass
            except OSError:
                pass
            cached = (exact, lower)
            dir_cache[dir_path] = cached

        exact_map, lower_map = cached
        if base in exact_map:
            return True, exact_map[base]
        low = base.lower()
        if low in lower_map and os.path.isfile(path):
            try:
                return True, os.stat(path).st_size
            except OSError:
                return False, 0
        return False, 0

    def _check_existing_local(
        self,
        download_path: str,
        expected_size: int,
        created_local: datetime.datetime,
        set_exif: bool,
        check_legacy_original: bool,
        dir_cache: Optional[Dict[str, Tuple[Dict[str, int], Dict[str, int]]]] = None,
    ) -> Tuple[bool, str]:
        """Mirror icloudpd's deduplication & size checks against existing local files."""
        candidate = download_path
        exists, local_size = self._lookup_cached_file(candidate, dir_cache)
        if not exists and check_legacy_original:
            legacy = add_suffix_to_filename("-original", download_path)
            legacy_exists, _ = self._lookup_cached_file(legacy, dir_cache)
            if legacy_exists:
                return True, legacy

        if exists:
            if local_size == expected_size:
                return True, candidate
            if set_exif and exif_datetime.has_own_exif_date(
                LOGGER,
                candidate,
                created_local.strftime("%Y:%m:%d %H:%M:%S"),
                local_size,
                expected_size,
            ):
                return True, candidate
            # Size mismatch -> dedup with -{size} suffix like icloudpd NAME_SIZE_DEDUP_WITH_SUFFIX
            dedup_path = (f"-{expected_size}.").join(download_path.rsplit(".", 1))
            dedup_exists, dedup_size = self._lookup_cached_file(dedup_path, dir_cache)
            if dedup_exists and dedup_size == expected_size:
                return True, dedup_path
            return False, dedup_path
        return False, candidate

    # ------------------------------------------------------------------
    # Sleep Guard & Worker Controls
    # ------------------------------------------------------------------
    def _start_caffeinate(self, enabled: bool) -> None:
        self._stop_caffeinate()
        if not enabled:
            return
        try:
            self._caffeinate_proc = subprocess.Popen(
                ["/usr/bin/caffeinate", "-dims", "-w", str(os.getpid())],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            self._caffeinate_proc = None

    def _stop_caffeinate(self) -> None:
        if self._caffeinate_proc is not None:
            try:
                self._caffeinate_proc.terminate()
                self._caffeinate_proc.wait(timeout=2)
            except Exception:
                pass
            self._caffeinate_proc = None

    def is_busy(self) -> bool:
        return bool(self._worker_thread and self._worker_thread.is_alive())

    def pause(self) -> None:
        if self.is_busy():
            self._pause_event.set()
            self.telemetry.set_state("paused", "Backup paused by user")
            self.telemetry.log("info", "Backup paused.")

    def resume(self) -> None:
        if self.is_busy():
            self._pause_event.clear()
            self.telemetry.set_state("running", "Resuming backup...")
            self.telemetry.log("info", "Backup resumed.")

    def cancel(self) -> None:
        if self.is_busy():
            self._cancel_event.set()
            self._pause_event.clear()
            self.telemetry.log("warn", "Stopping backup cleanly after current chunk...")

    def update_live_bandwidth_limit(self, mbps: float) -> None:
        self._rate_limiter.set_limit_mbps(mbps)

    # ------------------------------------------------------------------
    # Pre-Flight Dry Run & Full Backup Execution
    # ------------------------------------------------------------------
    def start_dry_run(self, account_id: Optional[int] = None) -> Dict[str, Any]:
        with self._worker_lock:
            if self.is_busy():
                return {"ok": False, "error": "Another scan or backup is already running."}
            self._cancel_event.clear()
            self._pause_event.clear()
            self.telemetry.reset()
            self.telemetry.mode = "dry_run"
            self.telemetry.set_state("scanning", "Scanning iCloud library and target drive...")
            self._worker_thread = threading.Thread(
                target=self._run_dry_run_worker,
                args=(account_id,),
                name="icloud-dry-run",
                daemon=True,
            )
            self._worker_thread.start()
            return {"ok": True}

    def _run_dry_run_worker(self, account_id: Optional[int]) -> None:
        try:
            acct, icloud = self._ensure_icloud_session(account_id)
            settings = self.db.get_settings()
            plan = self._plan_assets(acct, icloud, settings)
            if self._cancel_event.is_set():
                self.telemetry.set_state("cancelled", "Dry-run scan cancelled")
                return
            self._cached_plan = plan
            summary = plan["summary"]
            self.telemetry.preflight_summary = summary
            self.telemetry.total_items = summary["to_download_count"]
            self.telemetry.download_target_bytes = summary["to_download_bytes"]
            self.telemetry.total_bytes = summary["to_download_bytes"] + summary["already_backed_up_bytes"]
            self.telemetry.skipped_items = summary["already_backed_up_count"]
            self.telemetry.log(
                "info",
                f"Pre-Flight complete: {summary['to_download_count']} items to download "
                f"({summary['to_download_bytes'] / (1024**3):.2f} GB), "
                f"{summary['already_backed_up_count']} already backed up.",
            )
            self.telemetry.set_state("completed", "Pre-flight scan ready — click Start Backup to begin")
        except Exception as exc:
            self.telemetry.log("error", f"Pre-flight scan failed: {exc}")
            self.telemetry.set_state("error", "Pre-flight scan failed", str(exc))

    def start_backup(
        self,
        account_id: Optional[int] = None,
        use_cached_plan: bool = False,
        force_full_rescan: bool = False,
    ) -> Dict[str, Any]:
        with self._worker_lock:
            if self.is_busy():
                return {"ok": False, "error": "A backup task is already in progress."}
            self._cancel_event.clear()
            self._pause_event.clear()
            settings = self.db.get_settings()
            self.telemetry.reset()
            self.telemetry.mode = "backup"
            self.telemetry.set_state("scanning", "Preparing backup...")
            self._worker_thread = threading.Thread(
                target=self._run_backup_worker,
                args=(account_id, settings, use_cached_plan, force_full_rescan),
                name="icloud-backup",
                daemon=True,
            )
            self._worker_thread.start()
            return {"ok": True}

    def _wait_if_paused_or_disconnected(
        self, target_dir: str, expected_dev: int, expected_mount: str
    ) -> bool:
        """Pause cleanly when user requests pause or external volume disconnects; return False if cancelled."""
        if self._cancel_event.is_set():
            return False
        while self._pause_event.is_set() and not self._cancel_event.is_set():
            time.sleep(0.2)
        if self._cancel_event.is_set():
            return False

        ok_mount, mount_err = self._check_mount_cached(target_dir, expected_dev, expected_mount)
        if not ok_mount:
            self._pause_event.set()
            self.telemetry.set_state("paused", mount_err)
            self.telemetry.log("error", f"Auto-paused for drive safety: {mount_err}")
            while self._pause_event.is_set() and not self._cancel_event.is_set():
                time.sleep(0.5)
                ok_back, _ = check_mount_intact(target_dir, expected_dev, expected_mount)
                if ok_back:
                    break
            if self._cancel_event.is_set():
                return False
            self.telemetry.set_state("running", "External drive reconnected — resuming...")
        return True

    def _run_batch_tasks(
        self,
        acct: Dict[str, Any],
        icloud: PyiCloudService,
        tasks: List[Dict[str, Any]],
        concurrency: int,
        target_dir: str,
        expected_dev: int,
        expected_mount: str,
        set_exif: bool,
        write_xmp: bool,
        source_album: Any,
        raw_policy: RawTreatmentPolicy,
    ) -> None:
        with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="icv-dl") as pool:
            in_flight = set()
            next_idx = 0
            total_tasks = len(tasks)
            max_queued = concurrency * 2

            while next_idx < total_tasks or in_flight:
                if not self._wait_if_paused_or_disconnected(target_dir, expected_dev, expected_mount):
                    break

                while next_idx < total_tasks and len(in_flight) < max_queued:
                    if self._cancel_event.is_set() or self._pause_event.is_set():
                        break
                    t = tasks[next_idx]
                    fut = pool.submit(
                        self._execute_single_task,
                        acct=acct,
                        icloud=icloud,
                        task=t,
                        idx=next_idx + 1,
                        total=total_tasks,
                        expected_dev=expected_dev,
                        expected_mount=expected_mount,
                        set_exif=set_exif,
                        write_xmp=write_xmp,
                        source_album=source_album,
                        tasks=tasks,
                        raw_policy=raw_policy,
                    )
                    in_flight.add(fut)
                    next_idx += 1

                if in_flight:
                    done, in_flight = wait(in_flight, timeout=0.25, return_when=FIRST_COMPLETED)
                    for fut in done:
                        fut.result()

    @staticmethod
    def _filters_signature(settings: Dict[str, Any]) -> str:
        payload = {
            "size": settings.get("size", "original"),
            "live_photo_size": settings.get("live_photo_size", "original"),
            "live_photo_mov_policy": settings.get("live_photo_mov_policy", "suffix"),
            "raw_policy": settings.get("raw_policy", "as-is"),
            "folder_structure": settings.get("folder_structure", "{:%Y/%m/%d}"),
            "include_photos": bool(settings.get("include_photos", True)),
            "include_videos": bool(settings.get("include_videos", True)),
            "include_live_photos": bool(settings.get("include_live_photos", True)),
            "include_screenshots": bool(settings.get("include_screenshots", True)),
            "created_after": settings.get("created_after", ""),
            "created_before": settings.get("created_before", ""),
            "exclude_patterns": settings.get("exclude_patterns", ""),
            "recent_limit": int(settings.get("recent_limit") or 0),
            "until_found": int(settings.get("until_found") or 0),
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def _clone_album_with_offset(source_album: Any, offset: int) -> Any:
        if offset <= 0:
            return source_album
        if hasattr(source_album, "service_endpoint") and hasattr(source_album, "list_type"):
            cloned = PhotoAlbum(
                source_album.params,
                source_album.session,
                source_album.service_endpoint,
                source_album.name,
                source_album.list_type,
                source_album.obj_type,
                query_filter=source_album.query_filter,
                page_size=getattr(source_album, "page_size", 100),
                zone_id=getattr(source_album, "_zone_id", None),
            )
            cloned.offset = offset
            return cloned
        return itertools.islice(source_album, offset, None)

    def _run_streaming_backup(
        self,
        acct: Dict[str, Any],
        icloud: PyiCloudService,
        settings: Dict[str, Any],
        storage: Dict[str, Any],
        concurrency: int,
        target_dir: str,
        expected_dev: int,
        expected_mount: str,
        set_exif: bool,
        write_xmp: bool,
        force_full_rescan: bool = False,
    ) -> Tuple[bool, int]:
        """Stream CloudKit pages in a producer thread directly into download workers with backpressure.

        Returns (already_up_to_date, skipped_count).
        """
        if storage["free_bytes"] < SPACE_SAFETY_BUFFER_BYTES:
            raise RuntimeError(
                f"Insufficient free space on {storage['volume_name']}: less than 100 MB available."
            )

        ctx = self._prepare_scan_context(acct, icloud, settings)
        if self._cancel_event.is_set():
            return False, 0

        cur_counts = [int(b["count"]) for b in ctx["libraries_breakdown"]]
        filters_sig = self._filters_signature(settings)
        checkpoint = (
            None
            if force_full_rescan
            else self.db.get_scan_checkpoint(
                acct["id"], target_dir, ctx["library_name"], ctx["album_name"], filters_sig
            )
        )
        lib_start_offsets: List[int] = [0] * len(cur_counts)
        if checkpoint and ctx["recent_limit"] == 0 and ctx["until_found"] == 0:
            prev_counts = checkpoint.get("lib_counts") or []
            if checkpoint["completed"]:
                for i, cur_c in enumerate(cur_counts):
                    prev_c = int(prev_counts[i]) if i < len(prev_counts) else cur_c
                    if prev_c > 100:
                        lib_start_offsets[i] = max(0, min(cur_c, prev_c) - 100)
            else:
                cp_lib = int(checkpoint.get("lib_idx", 0))
                cp_off = int(checkpoint.get("next_offset", 0))
                for i, cur_c in enumerate(cur_counts):
                    if i < cp_lib:
                        lib_start_offsets[i] = cur_c
                    elif i == cp_lib:
                        prev_c = int(prev_counts[i]) if i < len(prev_counts) else cur_c
                        deleted_delta = max(0, prev_c - cur_c)
                        lib_start_offsets[i] = max(0, min(cur_c, cp_off - deleted_delta - 100))

        total_resumed_offset = sum(lib_start_offsets)
        lib_total = (
            min(ctx["album_total"], ctx["recent_limit"])
            if ctx["recent_limit"] > 0 and ctx["album_total"] > 0
            else ctx["album_total"]
        )
        with self.telemetry._lock:
            self.telemetry.streaming_scan_active = True
            self.telemetry.library_total_items = lib_total
            self.telemetry.stream_resume_offset = total_resumed_offset
            self.telemetry.scanned_library_assets = total_resumed_offset
            self.telemetry.skipped_items = total_resumed_offset

        album_suffix = f" / {ctx['album_name']}" if ctx["album_name"] else ""
        self.telemetry.log("info", f"Streaming iCloud scan & backup: {ctx['lib_desc']}{album_suffix}...")
        if total_resumed_offset > 0:
            self.telemetry.log(
                "info",
                f"Fast checkpoint resume: skipping ~{total_resumed_offset} already-verified items (starting directly at offset {total_resumed_offset}).",
            )
        self.telemetry.set_state(
            "running",
            f"Streaming scan & backup ({concurrency} parallel streams) to {storage['volume_name']}...",
        )

        # Unbounded metadata queue lets CloudKit scanning finish at full speed
        # without stalling behind slow external HDD writes; stale URLs batch-refresh cleanly.
        task_queue: queue.Queue[Optional[Dict[str, Any]]] = queue.Queue()
        all_tasks: List[Dict[str, Any]] = []
        stop_producer = threading.Event()
        producer_error: List[Exception] = []
        counts = self._empty_scan_counts()
        counts["already_backed_up_count"] = total_resumed_offset
        source_album_default = ctx["lib_sources"][0][2] if ctx["lib_sources"] else None
        raw_policy = ctx["raw_policy"]

        rank_lock = threading.Lock()
        pending_ranks: Dict[Tuple[int, int], int] = {}
        cur_scan_pos: List[int] = [0, 0]
        has_failure = False

        def _save_checkpoint(completed_flag: bool = False) -> None:
            if ctx["recent_limit"] > 0 or ctx["until_found"] > 0:
                return
            with rank_lock:
                if pending_ranks:
                    save_lib, save_off = min(pending_ranks.keys())
                else:
                    save_lib, save_off = cur_scan_pos[0], cur_scan_pos[1]
            try:
                self.db.upsert_scan_checkpoint(
                    acct["id"],
                    target_dir,
                    ctx["library_name"],
                    ctx["album_name"],
                    filters_sig,
                    save_lib,
                    save_off,
                    cur_counts,
                    completed=completed_flag,
                )
            except Exception:
                pass

        def _put_with_cancel(item: Optional[Dict[str, Any]]) -> bool:
            while not self._cancel_event.is_set() and not stop_producer.is_set():
                try:
                    task_queue.put(item, timeout=0.2)
                    return True
                except queue.Full:
                    continue
            return False

        def _produce() -> None:
            existing_db_batch: List[Dict[str, Any]] = []
            preview_items: List[Dict[str, Any]] = []
            dir_cache: Dict[str, Tuple[Dict[str, int], Dict[str, int]]] = {}
            seen_count = 0
            consecutive_existing = 0
            recent_limit = ctx["recent_limit"]
            until_found = ctx["until_found"]
            try:
                for lib_idx, (_lib_label, _lib_obj, source_album) in enumerate(ctx["lib_sources"]):
                    if self._cancel_event.is_set() or stop_producer.is_set():
                        break
                    if recent_limit > 0 and seen_count >= recent_limit:
                        break
                    start_off = lib_start_offsets[lib_idx] if lib_idx < len(lib_start_offsets) else 0
                    if lib_idx < len(cur_counts) and cur_counts[lib_idx] > 0 and start_off >= cur_counts[lib_idx]:
                        with rank_lock:
                            cur_scan_pos[0] = lib_idx + 1
                            cur_scan_pos[1] = 0
                        continue
                    iter_album = self._clone_album_with_offset(source_album, start_off)
                    lib_rank = start_off
                    for photo in iter_album:
                        if self._cancel_event.is_set() or stop_producer.is_set():
                            break
                        while self._pause_event.is_set() and not self._cancel_event.is_set() and not stop_producer.is_set():
                            time.sleep(0.2)
                        if self._cancel_event.is_set() or stop_producer.is_set():
                            break

                        seen_count += 1
                        lib_rank += 1
                        rank_0 = lib_rank - 1
                        if recent_limit > 0 and seen_count > recent_limit:
                            break

                        res = self._inspect_photo_asset(ctx, photo, source_album, lib_rank, dir_cache)
                        self._accumulate_inspection_counts(counts, res)

                        if not res["matched"]:
                            with self.telemetry._lock:
                                self.telemetry.scanned_library_assets += 1
                            with rank_lock:
                                cur_scan_pos[0] = lib_idx
                                cur_scan_pos[1] = lib_rank
                            continue

                        if res["existing_db_rows"]:
                            existing_db_batch.extend(res["existing_db_rows"])
                            if len(existing_db_batch) >= 500:
                                self.db.upsert_synced_items_batch(existing_db_batch)
                                existing_db_batch.clear()

                        with self.telemetry._lock:
                            self.telemetry.scanned_library_assets += 1
                            if res["existing_count"]:
                                self.telemetry.skipped_items += res["existing_count"]
                            if res["new_tasks"]:
                                self.telemetry.total_items += len(res["new_tasks"])
                                self.telemetry.download_target_bytes += res["new_bytes"]
                                self.telemetry.total_bytes = self.telemetry.download_target_bytes

                        with rank_lock:
                            if res["new_tasks"]:
                                pending_ranks[(lib_idx, rank_0)] = len(res["new_tasks"])
                            cur_scan_pos[0] = lib_idx
                            cur_scan_pos[1] = lib_rank

                        for t in res["new_tasks"]:
                            t["_cp_key"] = (lib_idx, rank_0)
                            t["_task_list_idx"] = len(all_tasks)
                            all_tasks.append(t)
                            if len(preview_items) < 200:
                                preview_items.append(
                                    {
                                        "filename": t["filename"],
                                        "rel_path": t["rel_path"],
                                        "size_bytes": int(t["version"].size or 0),
                                        "media_type": t["media_type"],
                                        "created_ts": t["created_local"].timestamp(),
                                    }
                                )
                            if not _put_with_cancel(t):
                                break

                        if seen_count % 100 == 0:
                            _save_checkpoint(completed_flag=False)

                        if res["asset_all_present"]:
                            consecutive_existing += 1
                            if until_found > 0 and consecutive_existing >= until_found:
                                self.telemetry.log(
                                    "info", f"Incremental stop after {until_found} consecutive existing assets."
                                )
                                break
                        else:
                            consecutive_existing = 0
            except Exception as exc:
                producer_error.append(exc)
            finally:
                if existing_db_batch:
                    try:
                        self.db.upsert_synced_items_batch(existing_db_batch)
                    except Exception:
                        pass
                    existing_db_batch.clear()
                _save_checkpoint(completed_flag=False)
                try:
                    summary, _ = self._build_scan_summary(
                        target_dir, counts, ctx["libraries_breakdown"], preview_items
                    )
                    self.telemetry.preflight_summary = summary
                except Exception:
                    pass
                with self.telemetry._lock:
                    self.telemetry.streaming_scan_active = False
                while not stop_producer.is_set():
                    try:
                        task_queue.put(None, timeout=0.2)
                        break
                    except queue.Full:
                        if self._cancel_event.is_set():
                            break

        producer_thread = threading.Thread(target=_produce, name="icv-scan", daemon=True)
        producer_thread.start()

        submitted_idx = 0
        space_error: Optional[RuntimeError] = None
        last_space_check = time.monotonic()
        fut_to_cp: Dict[Any, Optional[Tuple[int, int]]] = {}

        def _record_future_done(fut: Any) -> None:
            nonlocal has_failure
            cp_key = fut_to_cp.pop(fut, None)
            ok = bool(fut.result())
            if cp_key is not None:
                with rank_lock:
                    if ok:
                        rem = pending_ranks.get(cp_key, 1) - 1
                        if rem <= 0:
                            pending_ranks.pop(cp_key, None)
                        else:
                            pending_ranks[cp_key] = rem
                    else:
                        has_failure = True

        try:
            with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="icv-dl") as pool:
                in_flight = set()
                producer_done = False
                max_queued = concurrency * 2

                while not producer_done or in_flight:
                    if not self._wait_if_paused_or_disconnected(target_dir, expected_dev, expected_mount):
                        break

                    now_m = time.monotonic()
                    if now_m - last_space_check >= 5.0:
                        last_space_check = now_m
                        try:
                            if shutil.disk_usage(target_dir).free < SPACE_SAFETY_BUFFER_BYTES:
                                space_error = RuntimeError(
                                    f"Insufficient free space on {storage['volume_name']}: less than 100 MB remaining."
                                )
                                stop_producer.set()
                                producer_done = True
                                break
                        except OSError:
                            pass

                    while not producer_done and len(in_flight) < max_queued:
                        if self._cancel_event.is_set() or self._pause_event.is_set():
                            break
                        try:
                            item = task_queue.get(timeout=0.15 if not in_flight else 0.0)
                        except queue.Empty:
                            break
                        if item is None:
                            producer_done = True
                            break
                        submitted_idx += 1
                        task_idx = int(item.get("_task_list_idx", submitted_idx - 1)) + 1
                        fut = pool.submit(
                            self._execute_single_task,
                            acct=acct,
                            icloud=icloud,
                            task=item,
                            idx=task_idx,
                            total=0,
                            expected_dev=expected_dev,
                            expected_mount=expected_mount,
                            set_exif=set_exif,
                            write_xmp=write_xmp,
                            source_album=item.get("source_album") or source_album_default,
                            tasks=all_tasks,
                            raw_policy=raw_policy,
                        )
                        fut_to_cp[fut] = item.get("_cp_key")
                        in_flight.add(fut)

                    if in_flight:
                        done, in_flight = wait(in_flight, timeout=0.15, return_when=FIRST_COMPLETED)
                        for fut in done:
                            _record_future_done(fut)

                # Wait for any remaining started transfers cleanly if low-space triggered exit
                if space_error is not None and in_flight:
                    done, _ = wait(in_flight)
                    for fut in done:
                        _record_future_done(fut)
        finally:
            stop_producer.set()
            producer_thread.join(timeout=5.0)
            with self.telemetry._lock:
                self.telemetry.streaming_scan_active = False

        clean_complete = (
            not self._cancel_event.is_set()
            and not producer_error
            and space_error is None
            and not has_failure
        )
        _save_checkpoint(completed_flag=clean_complete)

        if space_error is not None:
            raise space_error
        if producer_error and not self._cancel_event.is_set():
            raise producer_error[0]

        if submitted_idx == 0 and not self._cancel_event.is_set():
            return True, counts["already_backed_up_count"]
        return False, counts["already_backed_up_count"]

    def _run_backup_worker(
        self,
        account_id: Optional[int],
        settings: Dict[str, Any],
        use_cached_plan: bool,
        force_full_rescan: bool = False,
    ) -> None:
        run_id: Optional[int] = None
        target_dir = normalize_target_root(settings["target_dir"])
        self._start_caffeinate(bool(settings.get("prevent_sleep", True)))

        try:
            acct, icloud = self._ensure_icloud_session(account_id)
            bw = float(settings.get("bandwidth_limit_mbps") or acct.get("bandwidth_limit_mbps") or 0.0)
            self._rate_limiter.set_limit_mbps(bw)

            storage = inspect_storage_path(target_dir)
            if not storage["is_mounted"]:
                raise RuntimeError(f"Target drive is not mounted: {target_dir}")
            if not storage["writable"]:
                raise RuntimeError(f"Target folder is not writable: {storage['anchor_path']}")
            os.makedirs(target_dir, exist_ok=True)

            run_id = self.db.create_run(acct["id"], "backup", target_dir)
            concurrency = max(1, min(16, int(settings.get("download_concurrency") or 4)))
            if settings.get("auto_tune_concurrency", True):
                try:
                    tuned = auto_tune_drive(target_dir, measure_speed=True)
                    rec = max(1, min(16, int(tuned.get("recommended_concurrency") or concurrency)))
                    if rec != concurrency:
                        concurrency = rec
                        self.db.update_settings({"download_concurrency": concurrency})
                    speed_note = (
                        f", {tuned['write_mbytes_s']} MB/s write"
                        if tuned.get("write_mbytes_s") is not None
                        else ""
                    )
                    self.telemetry.log(
                        "info",
                        f"Auto-tuned for {tuned['volume_name']} ({tuned['device_type']}, {tuned['protocol']}{speed_note}): {concurrency} parallel streams.",
                    )
                    if tuned.get("write_mbytes_s") is not None:
                        self.telemetry.set_drive_benchmark(
                            {
                                "volume_name": tuned["volume_name"],
                                "mount_point": tuned["mount_point"],
                                "test_size_mb": 8,
                                "write_mbytes_s": tuned["write_mbytes_s"],
                                "read_mbytes_s": tuned["read_mbytes_s"],
                                "tested_at": tuned["tested_at"],
                            }
                        )
                except Exception:
                    pass
            expected_dev = storage["st_dev"]
            expected_mount = storage["mount_point"]
            set_exif = bool(settings.get("set_exif_datetime", True))
            write_xmp = bool(settings.get("xmp_sidecar", False))
            self._last_mount_ok_ts = time.monotonic()

            with self._db_batch_lock:
                self._db_batch.clear()

            # Reuse fresh dry-run plan when user starts from verified Pre-Flight Scan
            use_preflight = bool(
                use_cached_plan
                and self._cached_plan
                and self._cached_plan["account_id"] == acct["id"]
                and self._cached_plan["summary"]["target_dir"] == target_dir
                and time.time() - self._cached_plan["summary"]["scanned_at"] < 300
            )

            try:
                if use_preflight:
                    plan = self._cached_plan
                    self.telemetry.log("info", "Using verified Pre-Flight queue.")
                    summary = plan["summary"]
                    self.telemetry.preflight_summary = summary
                    tasks: List[Dict[str, Any]] = plan["tasks"]
                    self.telemetry.skipped_items = summary["already_backed_up_count"]
                    self.telemetry.total_items = len(tasks)
                    self.telemetry.download_target_bytes = sum(int(t["version"].size or 0) for t in tasks)
                    self.telemetry.total_bytes = self.telemetry.download_target_bytes

                    if not summary["enough_space"]:
                        raise RuntimeError(
                            f"Insufficient free space on {storage['volume_name']}: needs "
                            f"{summary['to_download_bytes'] / (1024**3):.2f} GB, only "
                            f"{storage['free_bytes'] / (1024**3):.2f} GB available."
                        )

                    if not tasks:
                        self.telemetry.log("info", "Everything is already backed up and up to date!")
                        self.telemetry.set_state("completed", "All matching iCloud items are already backed up")
                        self.db.finish_run(
                            run_id,
                            {
                                "status": "completed",
                                "skipped_items": summary["already_backed_up_count"],
                            },
                        )
                        return

                    self.telemetry.set_state(
                        "running",
                        f"Backing up {len(tasks)} items ({concurrency} parallel streams) to {storage['volume_name']}...",
                    )
                    self._run_batch_tasks(
                        acct=acct,
                        icloud=icloud,
                        tasks=tasks,
                        concurrency=concurrency,
                        target_dir=target_dir,
                        expected_dev=expected_dev,
                        expected_mount=expected_mount,
                        set_exif=set_exif,
                        write_xmp=write_xmp,
                        source_album=plan.get("source_album"),
                        raw_policy=plan.get("raw_policy", RawTreatmentPolicy.AS_IS),
                    )
                else:
                    up_to_date, skipped_cnt = self._run_streaming_backup(
                        acct=acct,
                        icloud=icloud,
                        settings=settings,
                        storage=storage,
                        concurrency=concurrency,
                        target_dir=target_dir,
                        expected_dev=expected_dev,
                        expected_mount=expected_mount,
                        set_exif=set_exif,
                        write_xmp=write_xmp,
                        force_full_rescan=force_full_rescan,
                    )
                    if self._cancel_event.is_set():
                        self.telemetry.set_state("cancelled", "Backup stopped by user")
                        self.db.finish_run(run_id, {"status": "cancelled"})
                        return
                    if up_to_date:
                        self.telemetry.log("info", "Everything is already backed up and up to date!")
                        self.telemetry.set_state("completed", "All matching iCloud items are already backed up")
                        self.db.finish_run(
                            run_id,
                            {
                                "status": "completed",
                                "skipped_items": skipped_cnt,
                            },
                        )
                        return
            finally:
                self._flush_db_batch(force=True)

            snap = self.telemetry.snapshot()
            final_status = "cancelled" if self._cancel_event.is_set() else (
                "completed_with_errors" if snap["failed_items"] > 0 else "completed"
            )
            detail = (
                "Backup stopped by user"
                if self._cancel_event.is_set()
                else f"Backup finished: {snap['downloaded_items']} saved, {snap['failed_items']} failed"
            )
            self.telemetry.set_state(
                "cancelled" if self._cancel_event.is_set() else "completed",
                detail,
            )
            self.db.finish_run(
                run_id,
                {
                    "status": final_status,
                    "total_items": snap["total_items"],
                    "completed_items": snap["completed_items"],
                    "skipped_items": snap["skipped_items"],
                    "failed_items": snap["failed_items"],
                    "total_bytes": snap["download_target_bytes"],
                    "downloaded_bytes": snap["downloaded_bytes"],
                    "avg_net_mbps": snap["avg_net_mbps"],
                    "avg_disk_mbytes_s": snap["avg_disk_mbytes_s"],
                    "elapsed_seconds": snap["elapsed_seconds"],
                },
            )
            self.telemetry.log("info", detail)
            if not self._cancel_event.is_set() and os.environ.get("ICLOUD_VAULT_NO_NOTIFY") != "1":
                send_macos_notification("iCloud Downloader", detail)
        except Exception as exc:
            self.telemetry.log("error", f"Backup failed: {exc}")
            self.telemetry.set_state("error", "Backup failed", str(exc))
            if os.environ.get("ICLOUD_VAULT_NO_NOTIFY") != "1":
                send_macos_notification("iCloud Downloader Backup Failed", str(exc)[:140])
            if run_id is not None:
                snap = self.telemetry.snapshot()
                self.db.finish_run(
                    run_id,
                    {
                        "status": "error",
                        "total_items": snap["total_items"],
                        "completed_items": snap["completed_items"],
                        "skipped_items": snap["skipped_items"],
                        "failed_items": snap["failed_items"],
                        "total_bytes": snap["download_target_bytes"],
                        "downloaded_bytes": snap["downloaded_bytes"],
                        "elapsed_seconds": snap["elapsed_seconds"],
                        "error_summary": str(exc),
                    },
                )
        finally:
            self._stop_caffeinate()

    def _check_mount_cached(self, target_dir: str, expected_dev: int, expected_mount: str) -> Tuple[bool, str]:
        now = time.monotonic()
        with self._mount_check_lock:
            if now - self._last_mount_ok_ts < 1.0:
                return True, "ok"
            ok, err = check_mount_intact(target_dir, expected_dev, expected_mount)
            if ok:
                self._last_mount_ok_ts = now
            return ok, err

    def _get_worker_session(self, icloud: PyiCloudService) -> requests.Session:
        """Per-thread requests.Session with pooled HTTP keep-alive and without PyiCloudSession file locks."""
        sess: Optional[requests.Session] = getattr(self._thread_local, "cdn_session", None)
        if sess is not None:
            return sess

        class _TimeoutAdapter(HTTPAdapter):
            def send(self, request: Any, **kwargs: Any) -> Any:
                kwargs.setdefault("timeout", (12, 60))
                return super().send(request, **kwargs)

        sess = requests.Session()
        adapter = _TimeoutAdapter(pool_connections=16, pool_maxsize=16)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        base_sess = getattr(getattr(icloud, "photos", None), "session", None)
        if base_sess is not None:
            try:
                sess.headers.update(dict(getattr(base_sess, "headers", {}) or {}))
                if getattr(base_sess, "cookies", None) is not None:
                    sess.cookies.update(base_sess.cookies)
            except Exception:
                pass
        self._thread_local.cdn_session = sess
        return sess

    def _record_synced_item_fast(self, item: Dict[str, Any]) -> None:
        batch_to_flush: Optional[List[Dict[str, Any]]] = None
        with self._db_batch_lock:
            self._db_batch.append(item)
            if len(self._db_batch) >= 30:
                batch_to_flush = list(self._db_batch)
                self._db_batch.clear()
        if batch_to_flush:
            self.db.upsert_synced_items_batch(batch_to_flush)

    def _flush_db_batch(self, force: bool = False) -> None:
        batch_to_flush: Optional[List[Dict[str, Any]]] = None
        with self._db_batch_lock:
            if self._db_batch and (force or len(self._db_batch) >= 30):
                batch_to_flush = list(self._db_batch)
                self._db_batch.clear()
        if batch_to_flush:
            self.db.upsert_synced_items_batch(batch_to_flush)

    def _refresh_upcoming_urls(
        self,
        source_album: Any,
        tasks: List[Dict[str, Any]],
        start_idx: int,
        raw_policy: RawTreatmentPolicy,
        window_size: int = 160,
        stale_fetched_at: Optional[float] = None,
    ) -> int:
        """Re-query CloudKit around the current asset rank to obtain fresh non-expired download URLs."""
        if not tasks or start_idx >= len(tasks):
            return 0
        with self._refresh_lock:
            cur_fetched = float(tasks[start_idx].get("fetched_at", 0))
            # Skip redundant CloudKit query only if another thread already refreshed after stale_fetched_at
            if stale_fetched_at is not None and cur_fetched > stale_fetched_at:
                return 1
            if stale_fetched_at is None and (time.time() - cur_fetched) < 10.0:
                return 1
            target_album = tasks[start_idx].get("source_album") or source_album
            if not target_album:
                return 0
            target_rank = int(tasks[start_idx].get("asset_rank", 0))
            window_tasks = [
                t for t in tasks[start_idx : start_idx + window_size]
                if (t.get("source_album") or source_album) is target_album
            ]
            by_asset_id: Dict[str, List[Dict[str, Any]]] = {}
            for t in window_tasks:
                by_asset_id.setdefault(t["photo"].id, []).append(t)

            if hasattr(target_album, "service_endpoint") and hasattr(target_album, "list_type"):
                query_album: Any = PhotoAlbum(
                    target_album.params,
                    target_album.session,
                    target_album.service_endpoint,
                    target_album.name,
                    target_album.list_type,
                    target_album.obj_type,
                    query_filter=target_album.query_filter,
                    page_size=getattr(target_album, "page_size", 100),
                    zone_id=getattr(target_album, "_zone_id", None),
                )
                query_album.offset = max(0, target_rank - 10)
            else:
                query_album = target_album

            refreshed = 0
            now = time.time()
            for scanned, fresh_photo in enumerate(query_album):
                if self._cancel_event.is_set() or scanned > window_size + 120:
                    break
                matching = by_asset_id.pop(fresh_photo.id, None)
                if not matching:
                    continue
                try:
                    versions_map = fresh_photo.versions_with_raw_policy(raw_policy)
                except Exception:
                    continue
                for t in matching:
                    sz = t["size_enum"]
                    if sz in versions_map:
                        t["photo"] = fresh_photo
                        t["version"] = versions_map[sz]
                        t["fetched_at"] = now
                        refreshed += 1
                if not by_asset_id:
                    break

            if refreshed > 0:
                self.telemetry.log("info", f"Refreshed fresh iCloud download URLs for {refreshed} queued items.")
            return refreshed

    def _execute_single_task(
        self,
        acct: Dict[str, Any],
        icloud: PyiCloudService,
        task: Dict[str, Any],
        idx: int,
        total: int,
        expected_dev: int,
        expected_mount: str,
        set_exif: bool,
        write_xmp: bool,
        source_album: Any = None,
        tasks: Optional[List[Dict[str, Any]]] = None,
        raw_policy: RawTreatmentPolicy = RawTreatmentPolicy.AS_IS,
    ) -> bool:
        refresh_tasks = tasks if tasks is not None else [task]
        refresh_idx = (idx - 1) if tasks is not None else 0
        task_album = task.get("source_album") or source_album
        if (
            task_album is not None
            and time.time() - float(task.get("fetched_at", 0)) > 600
        ):
            try:
                self._refresh_upcoming_urls(task_album, refresh_tasks, refresh_idx, raw_policy)
            except Exception as exc:
                self.telemetry.log("warn", f"Could not pre-refresh download URLs: {exc}")

        photo: PhotoAsset = task["photo"]
        version = task["version"]
        download_path: str = task["download_path"]
        target_root: str = task["target_root"]
        expected_size = int(version.size or 0)

        os.makedirs(os.path.dirname(download_path), exist_ok=True)
        checksum_bytes = base64.b64decode(version.checksum) if version.checksum else os.urandom(12)
        checksum32 = base64.b32encode(checksum_bytes).decode()
        temp_path = os.path.join(os.path.dirname(download_path), f"{checksum32}.part")

        initial_offset = os.path.getsize(temp_path) if os.path.exists(temp_path) else 0
        self.telemetry.start_file_transfer(idx, task["filename"], task["media_type"], expected_size, initial_offset)
        total_disp = total if total > 0 else max(self.telemetry.total_items, idx)
        if self.telemetry.streaming_scan_active:
            self.telemetry.phase_detail = (
                f"Streaming ({self.telemetry.completed_items}/{total_disp} queued, "
                f"{self.telemetry.scanned_library_assets} scanned): {task['filename']}"
            )
        else:
            self.telemetry.phase_detail = f"Downloading ({self.telemetry.completed_items}/{total_disp}): {task['filename']}"

        if initial_offset > 0:
            with self.telemetry._lock:
                self.telemetry.downloaded_bytes += min(initial_offset, expected_size)

        success = False
        sha256_hex = ""
        err_msg = ""
        url_refreshed_for_item = False
        worker_session = self._get_worker_session(icloud)

        try:
            for attempt in range(3):
                if self._cancel_event.is_set():
                    return False
                photo = task["photo"]
                version = task["version"]
                attempt_fetched_at = float(task.get("fetched_at", 0))
                try:
                    append_mode = os.path.exists(temp_path)
                    current_size = os.path.getsize(temp_path) if append_mode else 0
                    if expected_size > 0 and current_size > expected_size:
                        os.remove(temp_path)
                        append_mode = False
                        current_size = 0

                    resp = photo.download(worker_session, version.url, current_size)
                    try:
                        if resp.status_code == 410:
                            raise PyiCloudAPIResponseException("Gone", "410")
                        if not resp.ok:
                            raise RuntimeError(f"HTTP {resp.status_code} downloading {task['filename']}")

                        body_start = icloudpd_download.content_range_start(resp)
                        if append_mode and body_start != current_size:
                            if body_start != 0:
                                raise RuntimeError(f"Unexpected Content-Range offset {body_start} != {current_size}")
                            append_mode = False
                            current_size = 0

                        hasher = hashlib.sha256() if not append_mode else None
                        with open(temp_path, "ab" if append_mode else "wb", buffering=1048576) as f:
                            for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
                                if self._cancel_event.is_set():
                                    return False
                                while self._pause_event.is_set() and not self._cancel_event.is_set():
                                    time.sleep(0.15)
                                if self._cancel_event.is_set():
                                    return False
                                if not chunk:
                                    continue

                                self._rate_limiter.consume(len(chunk), self._cancel_event, self._pause_event)
                                if self._cancel_event.is_set():
                                    return False

                                ok_mount, mount_err = self._check_mount_cached(target_root, expected_dev, expected_mount)
                                if not ok_mount:
                                    raise OSError(mount_err)

                                self.telemetry.add_transfer_bytes(idx, len(chunk))
                                f.write(chunk)
                                self.telemetry.add_disk_bytes(len(chunk))
                                if hasher is not None:
                                    hasher.update(chunk)

                        final_size = os.path.getsize(temp_path)
                        if expected_size and final_size < expected_size:
                            continue
                        if expected_size and final_size != expected_size:
                            os.remove(temp_path)
                            raise RuntimeError(f"Size mismatch ({final_size} != {expected_size})")

                        if hasher is None:
                            hasher = hashlib.sha256()
                            with open(temp_path, "rb") as rf:
                                while True:
                                    buf = rf.read(262144)
                                    if not buf:
                                        break
                                    hasher.update(buf)
                        sha256_hex = hasher.hexdigest()

                        os.replace(temp_path, download_path)
                        if set_exif and task["filename"].lower().endswith((".jpg", ".jpeg")):
                            if not exif_datetime.get_photo_exif(LOGGER, download_path):
                                exif_datetime.set_photo_exif(
                                    LOGGER,
                                    download_path,
                                    task["created_local"].strftime("%Y:%m:%d %H:%M:%S"),
                                )
                        icloudpd_download.set_utime(download_path, task["created_local"])
                        if write_xmp and not task["is_live_photo"]:
                            generate_xmp_file(
                                LOGGER,
                                download_path,
                                photo._asset_record,
                                False,
                                task["size_enum"]
                                if isinstance(task["size_enum"], AssetVersionSize)
                                else AssetVersionSize.ORIGINAL,
                            )
                        success = True
                        break
                    finally:
                        resp.close()

                except PyiCloudAPIResponseException as exc:
                    err_msg = str(exc)
                    if "Invalid global session" in err_msg:
                        with self._auth_lock:
                            icloud.authenticate()
                        if task_album is not None:
                            self._refresh_upcoming_urls(
                                task_album, refresh_tasks, refresh_idx, raw_policy, stale_fetched_at=attempt_fetched_at
                            )
                    elif ("410" in err_msg or "Gone" in err_msg) and not url_refreshed_for_item:
                        url_refreshed_for_item = True
                        if task_album is not None:
                            refreshed = self._refresh_upcoming_urls(
                                task_album, refresh_tasks, refresh_idx, raw_policy, stale_fetched_at=attempt_fetched_at
                            )
                            if refreshed > 0:
                                continue
                        time.sleep(0.5)
                    else:
                        time.sleep((attempt + 1) * 1.5)
                except (ChunkedEncodingError, RequestsConnectionError, PyiCloudConnectionErrorException) as exc:
                    err_msg = str(exc)
                    time.sleep((attempt + 1) * 1.5)
                except OSError as exc:
                    err_msg = str(exc)
                    break
                except Exception as exc:
                    err_msg = str(exc)
                    break
        finally:
            self.telemetry.finish_file_transfer(idx)

        with self.telemetry._lock:
            self.telemetry.completed_items += 1
            if success:
                self.telemetry.downloaded_items += 1
            else:
                self.telemetry.failed_items += 1

        self._record_synced_item_fast(
            {
                "account_id": acct["id"],
                "asset_id": photo.id,
                "version_key": task["version_key"],
                "filename": task["filename"],
                "rel_path": task["rel_path"],
                "full_path": download_path,
                "target_root": target_root,
                "size_bytes": os.path.getsize(download_path) if success and os.path.exists(download_path) else expected_size,
                "sha256": sha256_hex,
                "checksum_b64": str(version.checksum or ""),
                "media_type": task["media_type"],
                "is_screenshot": task["is_screenshot"],
                "is_live_photo": task["is_live_photo"],
                "album_name": task["album_name"],
                "created_ts": task["created_local"].timestamp(),
                "status": "verified" if success else "failed",
                "error_msg": "" if success else err_msg,
                "verified_at": time.time() if success else None,
            }
        )
        if success:
            self.telemetry.log("info", f"Saved {task['rel_path']}")
        else:
            self.telemetry.log("error", f"Failed {task['filename']}: {err_msg}")
        return success

    def start_retry_failed(self, account_id: Optional[int] = None) -> Dict[str, Any]:
        """Re-run backup for failed items recorded in SQLite."""
        with self._worker_lock:
            if self.is_busy():
                return {"ok": False, "error": "Another operation is currently running."}
            settings = self.db.get_settings()
            target_dir = normalize_target_root(settings["target_dir"])
            acct = self.db.get_account(account_id) if account_id else self.db.get_active_account()
            if not acct:
                return {"ok": False, "error": "No active account found."}
            failed = self.db.get_failed_items(target_dir, acct["id"])
            if not failed:
                return {"ok": False, "error": "No failed items pending retry."}
            # Running incremental backup cleanly re-queues missing items (including previously failed ones)
            return self.start_backup(account_id=acct["id"], use_cached_plan=False)
