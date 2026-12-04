"""Comprehensive tests for iCloud Vault backend, engine, telemetry, gallery, and API."""

from __future__ import annotations

import base64
import datetime
import hashlib
import io
import json
import os
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
sys.path.insert(0, str(SRC_DIR))

from backend.backup_engine import BackupEngine, TokenBucketLimiter, _format_relative_dir
from backend.gallery_and_cleaner import GalleryAndCleaner
from backend.server import create_app
from backend.state_db import StateDB
from backend.storage import (
    _AUTO_TUNE_CACHE,
    _DISKUTIL_CACHE,
    _classify_drive_profile,
    _diskutil_info,
    auto_tune_drive,
    benchmark_drive_speed,
    check_mount_intact,
    inspect_storage_path,
    list_storage_drives,
)
from backend.telemetry import TelemetryTracker
from pyicloud_ipd.item_type import AssetItemType
from pyicloud_ipd.version_size import AssetVersionSize, LivePhotoVersionSize


def _make_tiny_png(path: Path) -> bytes:
    """Create a valid 4x4 RGBA PNG on disk and return its bytes."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)

    raw = b"".join(b"\x00" + (b"\x20\x80\xff\xff" * 4) for _ in range(4))
    ihdr = struct.pack("!IIBBBBB", 4, 4, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    path.write_bytes(png)
    return png


class _FakeResponse:
    def __init__(self, data: bytes, start: int = 0) -> None:
        self._slice = data[start:]
        self.ok = True
        self.status_code = 206 if start > 0 else 200
        self.headers = {
            "Content-Range": f"bytes {start}-{len(data) - 1}/{len(data)}",
            "Content-Length": str(len(self._slice)),
        }

    def iter_content(self, chunk_size: int = 65536):
        for i in range(0, len(self._slice), chunk_size):
            yield self._slice[i : i + chunk_size]

    def close(self) -> None:
        pass


class _FakeVersion:
    def __init__(self, payload: bytes, url: str = "https://example.invalid/asset", vtype: str = "public.jpeg") -> None:
        self.size = len(payload)
        self.url = url
        self.type = vtype
        self.checksum = base64.b64encode(hashlib.md5(payload).digest()).decode()
        self._payload = payload


class _FakePhotoAsset:
    def __init__(
        self,
        asset_id: str,
        filename: str,
        payload: bytes,
        created: datetime.datetime,
        item_type: AssetItemType = AssetItemType.IMAGE,
        is_screenshot: bool = False,
        live_payload: bytes | None = None,
    ) -> None:
        self.id = asset_id
        self._filename = filename
        self.size = len(payload)
        self.created = created
        self.item_type = item_type
        self.item_type_extension = "MOV" if item_type == AssetItemType.MOVIE else "JPG"
        self.is_screenshot = is_screenshot
        self._payload = payload
        self._versions_map = {AssetVersionSize.ORIGINAL: _FakeVersion(payload)}
        if live_payload is not None:
            self._versions_map[LivePhotoVersionSize.ORIGINAL] = _FakeVersion(live_payload, url="https://example.invalid/live", vtype="com.apple.quicktime-movie")
        self._asset_record = {
            "recordName": asset_id,
            "recordChangeTag": "tag1",
            "fields": {},
        }

    def calculate_filename(self) -> str:
        return self._filename

    def versions_with_raw_policy(self, _raw_policy):
        return self._versions_map

    def download(self, _session, url: str, start: int = 0):
        for ver in self._versions_map.values():
            if ver.url == url:
                return _FakeResponse(ver._payload, start=start)
        return _FakeResponse(self._payload, start=start)


class _FakeAlbum:
    def __init__(self, assets: list[_FakePhotoAsset]) -> None:
        self._assets = assets

    def __iter__(self):
        return iter(self._assets)

    def __len__(self) -> int:
        return len(self._assets)


class _FakeLibrary:
    def __init__(self, assets: list[_FakePhotoAsset]) -> None:
        self.all = _FakeAlbum(assets)
        self.albums = {"Vacation": _FakeAlbum(assets[:1])}
        self.zone_id = {"zoneName": "PrimarySync"}
        self.service_endpoint = "https://example.invalid"
        self.params = {}
        self.session = None


class _FakePhotosService:
    def __init__(self, assets: list[_FakePhotoAsset]) -> None:
        lib = _FakeLibrary(assets)
        self.private_libraries = {"PrimarySync": lib}
        self.shared_libraries = {}
        self.all = lib.all
        self.albums = lib.albums
        self.session = None


class _FakePyiCloudService:
    requires_2fa = False
    requires_2sa = False

    def __init__(self, assets: list[_FakePhotoAsset]) -> None:
        self.photos = _FakePhotosService(assets)

    def authenticate(self) -> None:
        pass


class ICloudVaultTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        os.environ["ICLOUD_VAULT_DATA_DIR"] = str(self.tmp_path / "app_data")
        os.environ["ICLOUD_VAULT_THUMB_DIR"] = str(self.tmp_path / "thumbs")
        os.environ["ICLOUD_VAULT_NO_NOTIFY"] = "1"
        self.backup_dir = self.tmp_path / "backup_dest"
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.db = StateDB()
        self.db.update_settings({"target_dir": str(self.backup_dir)})

    def tearDown(self) -> None:
        os.environ.pop("ICLOUD_VAULT_DATA_DIR", None)
        os.environ.pop("ICLOUD_VAULT_THUMB_DIR", None)
        os.environ.pop("ICLOUD_VAULT_NO_NOTIFY", None)
        self.tmp.cleanup()

    def test_state_db_accounts_and_settings(self) -> None:
        a1 = self.db.upsert_account("alice@icloud.com", label="Alice", domain="com")
        a2 = self.db.upsert_account("bob@icloud.com", label="Bob", domain="cn", set_active=True)
        self.assertEqual(self.db.get_active_account()["id"], a2["id"])
        self.db.set_active_account(a1["id"])
        self.assertEqual(self.db.get_active_account()["apple_id"], "alice@icloud.com")
        self.db.delete_account(a1["id"])
        self.assertEqual(self.db.get_active_account()["id"], a2["id"])

    def test_storage_inspect_mount_safety_and_benchmark(self) -> None:
        info = inspect_storage_path(str(self.backup_dir))
        self.assertTrue(info["writable"])
        self.assertGreater(info["free_bytes"], 0)
        self.assertGreaterEqual(info["used_percent"], 0.0)

        drives = list_storage_drives()
        self.assertTrue(len(drives) >= 1)

        ok, _ = check_mount_intact("/Volumes/DefinitelyUnmountedDriveXYZ/iCloud", 123, "/Volumes/DefinitelyUnmountedDriveXYZ")
        self.assertFalse(ok)

        bench = benchmark_drive_speed(str(self.backup_dir), size_mb=8)
        self.assertGreater(bench["write_mbytes_s"], 0)
        self.assertGreater(bench["read_mbytes_s"], 0)
        # Ensure temp benchmark file was cleaned up
        leftover = [p for p in self.backup_dir.iterdir() if p.name.startswith(".icloudvault_speedtest")]
        self.assertEqual(leftover, [])

    def test_telemetry_elapsed_pause_and_eta(self) -> None:
        t = TelemetryTracker()
        t.download_target_bytes = 10_000_000
        t.total_items = 2
        t.set_state("running", "Downloading")
        t.net_ema_bytes_s = 2_000_000.0
        t._eta_ema_bytes_s = 2_000_000.0
        t.add_network_bytes(2_000_000)
        t.add_disk_bytes(2_000_000)
        time.sleep(0.15)
        snap1 = t.snapshot()
        self.assertAlmostEqual(snap1["progress_percent"], 20.0, delta=0.2)
        self.assertGreater(snap1["elapsed_seconds"], 0.0)
        self.assertAlmostEqual(snap1["eta_seconds"], 4.0, delta=1.5)
        # Ensure ETA does not flicker sec-by-sec on transient speed spikes
        t.net_ema_bytes_s = 200_000.0
        snap2 = t.snapshot()
        self.assertEqual(snap2["eta_seconds"], snap1["eta_seconds"])

        # Ensure ETA counts down smoothly in 1-second increments
        time.sleep(1.05)
        snap3 = t.snapshot()
        self.assertLessEqual(snap3["eta_seconds"], snap1["eta_seconds"] - 1.0)

        # Verify scan-phase honesty vs exact finalized totals
        t2 = TelemetryTracker()
        t2.streaming_scan_active = True
        t2.library_total_items = 1000
        t2.scanned_library_assets = 250
        t2.download_target_bytes = 5_000_000
        t2.set_state("running", "Streaming")
        t2.add_network_bytes(1_000_000)
        snap_scan = t2.snapshot()
        self.assertFalse(snap_scan["totals_exact"])
        self.assertIsNone(snap_scan["eta_seconds"])
        self.assertAlmostEqual(snap_scan["progress_percent"], 25.0, delta=0.1)

        t2.streaming_scan_active = False
        t2._eta_ema_bytes_s = 1_000_000.0
        snap_exact = t2.snapshot()
        self.assertTrue(snap_exact["totals_exact"])
        self.assertAlmostEqual(snap_exact["progress_percent"], 20.0, delta=0.1)
        self.assertIsNotNone(snap_exact["eta_seconds"])

        t.set_state("paused", "Paused")
        e_paused = t.snapshot()["elapsed_seconds"]
        time.sleep(0.15)
        self.assertAlmostEqual(t.snapshot()["elapsed_seconds"], e_paused, delta=0.05)

    def test_folder_templates_and_rate_limiter(self) -> None:
        dt = datetime.datetime(2026, 12, 4, 15, 30, tzinfo=datetime.timezone.utc)
        self.assertEqual(_format_relative_dir("{:%Y/%m/%d}", dt, ""), "2026/12/04")
        self.assertEqual(_format_relative_dir("{album}/{:%Y}", dt, "Japan Trip"), "Japan Trip/2026")
        self.assertEqual(_format_relative_dir("none", dt, ""), "")

        limiter = TokenBucketLimiter(10.0)
        cancel = threading.Event()
        pause = threading.Event()
        t0 = time.monotonic()
        limiter.consume(32768, cancel, pause)
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_dry_run_backup_audit_gallery_and_space_saver(self) -> None:
        t = TelemetryTracker()
        t.start_sampler()
        engine = BackupEngine(self.db, t)
        gallery = GalleryAndCleaner(self.db, engine)

        acct = self.db.upsert_account("tester@icloud.com", label="Tester")
        png_bytes = _make_tiny_png(self.tmp_path / "sample.png")
        vid_bytes = b"FAKE_MOV_DATA_" * 5000
        live_bytes = b"FAKE_LIVE_MOV_" * 1000
        old_dt = datetime.datetime(2025, 1, 15, 10, 0, tzinfo=datetime.timezone.utc)

        assets = [
            _FakePhotoAsset("asset-1", "IMG_0001.JPG", png_bytes, old_dt, AssetItemType.IMAGE, live_payload=live_bytes),
            _FakePhotoAsset("asset-2", "VID_0002.MOV", vid_bytes, old_dt, AssetItemType.MOVIE),
        ]
        fake_icloud = _FakePyiCloudService(assets)

        try:
            with patch.object(engine, "_ensure_icloud_session", return_value=(acct, fake_icloud)):
                engine.start_dry_run(acct["id"])
                while engine.is_busy():
                    time.sleep(0.05)

                snap_dry = t.snapshot()
                self.assertEqual(snap_dry["state"], "completed")
                pf = snap_dry["preflight_summary"]
                self.assertEqual(pf["to_download_count"], 3)  # JPG + Live MOV + Video
                self.assertTrue(pf["enough_space"])

                # Execute real backup using cached preflight plan
                engine.start_backup(acct["id"], use_cached_plan=True)
                while engine.is_busy():
                    time.sleep(0.05)

                snap_done = t.snapshot()
                self.assertEqual(snap_done["state"], "completed")
                self.assertEqual(snap_done["downloaded_items"], 3)
                self.assertEqual(snap_done["failed_items"], 0)
                self.assertEqual(snap_done["progress_percent"], 100.0)

                # Gallery listing + thumbnail creation
                gal = gallery.list_gallery_items(str(self.backup_dir))
                self.assertGreaterEqual(gal["total"], 2)

                # Integrity audit
                audit = gallery.run_integrity_audit(str(self.backup_dir), compute_hashes=True)
                self.assertEqual(audit["total_checked"], 3)
                self.assertEqual(audit["verified_ok"], 3)
                self.assertEqual(audit["missing_count"], 0)

                # CSV & JSON manifest export
                csv_name, _, csv_body = gallery.export_manifest(str(self.backup_dir), "csv")
                self.assertTrue(csv_name.endswith(".csv"))
                self.assertIn("IMG_0001.JPG", csv_body)

                # Tamper detection test
                saved_jpg = next(self.backup_dir.rglob("IMG_0001.JPG"))
                saved_jpg.write_bytes(b"corrupted")
                audit2 = gallery.run_integrity_audit(str(self.backup_dir), compute_hashes=True)
                self.assertEqual(audit2["size_mismatch_count"], 1)

                # Restore file for Space Saver dry-run + execute test
                saved_jpg.write_bytes(png_bytes)
                preview = gallery.preview_space_saver(older_than_days=30, account_id=acct["id"])
                self.assertEqual(preview["candidate_count"], 2)

                bad = gallery.execute_space_saver(preview["confirmation_token"], "wrong")
                self.assertFalse(bad["ok"])

                with patch("backend.gallery_and_cleaner.delete_photo", return_value=True) as mock_del:
                    good = gallery.execute_space_saver(preview["confirmation_token"], str(preview["candidate_count"]))
                    self.assertTrue(good["ok"])
                    self.assertEqual(good["deleted"], 2)
                    self.assertEqual(mock_del.call_count, 2)
        finally:
            t.stop_sampler()

    def test_flask_api_routes_and_range_streaming(self) -> None:
        vid_file = self.backup_dir / "2026" / "12" / "04" / "clip.mov"
        vid_file.parent.mkdir(parents=True, exist_ok=True)
        vid_file.write_bytes(b"0123456789" * 100)

        app = create_app(SRC_DIR, auth_token="secret-tok")
        client = app.test_client()

        self.assertEqual(client.get("/api/health").status_code, 200)
        self.assertEqual(client.get("/api/telemetry").status_code, 401)
        self.assertEqual(client.get("/api/telemetry", headers={"X-Vault-Token": "secret-tok"}).status_code, 200)

        r_range = client.get(
            "/api/gallery/media?path=2026/12/04/clip.mov&token=secret-tok",
            headers={"Range": "bytes=10-19"},
        )
        self.assertEqual(r_range.status_code, 206)
        self.assertEqual(r_range.data, b"0123456789")
        self.assertEqual(r_range.headers["Content-Range"], "bytes 10-19/1000")

        r_bench = client.post(
            "/api/storage/benchmark",
            headers={"X-Vault-Token": "secret-tok"},
            json={"target_dir": str(self.backup_dir), "size_mb": 8},
        )
        self.assertEqual(r_bench.status_code, 200)
        self.assertGreater(r_bench.get_json()["write_mbytes_s"], 0)

        # Native UI event queue must enforce auth, validate actions, and drain once
        self.assertEqual(
            client.post("/api/native/ui-event", json={"action": "openSettings"}).status_code,
            401,
        )
        self.assertEqual(
            client.post(
                "/api/native/ui-event",
                headers={"X-Vault-Token": "secret-tok"},
                json={"action": "bogusAction"},
            ).status_code,
            400,
        )
        self.assertEqual(
            client.post(
                "/api/native/ui-event",
                headers={"X-Vault-Token": "secret-tok"},
                json={"action": "openSettings"},
            ).status_code,
            200,
        )
        tel_1 = client.get("/api/telemetry", headers={"X-Vault-Token": "secret-tok"}).get_json()
        self.assertEqual(tel_1["ui_events"], [{"action": "openSettings"}])
        tel_2 = client.get("/api/telemetry", headers={"X-Vault-Token": "secret-tok"}).get_json()
        self.assertEqual(tel_2["ui_events"], [])

        self.assertEqual(
            client.post(
                "/api/native/ui-event",
                headers={"X-Vault-Token": "secret-tok"},
                json={"action": "folderPicked", "path": "/tmp/test-vault"},
            ).status_code,
            200,
        )
        poll_1 = client.get(
            "/api/native/ui-events?wait=0",
            headers={"X-Vault-Token": "secret-tok"},
        ).get_json()
        self.assertEqual(poll_1["events"], [{"action": "folderPicked", "path": "/tmp/test-vault"}])
        poll_2 = client.get(
            "/api/native/ui-events?wait=0",
            headers={"X-Vault-Token": "secret-tok"},
        ).get_json()
        self.assertEqual(poll_2["events"], [])

    def test_mfa_2fa_checked_before_2sa_when_both_true(self) -> None:
        """pyicloud_ipd returns requires_2sa=True on HSA2 accounts; 2FA must take precedence."""
        t = TelemetryTracker()
        engine = BackupEngine(self.db, t)
        acct = self.db.upsert_account("mfa@icloud.com", label="MFA")

        class _Fake2FASession:
            requires_2fa = True
            requires_2sa = True
            trusted_devices: list = []

            def __init__(self) -> None:
                self.validated_push: list[str] = []
                self.sms_sent: list[int] = []
                self.validated_sms: list[tuple[int, str]] = []

            def send_2fa_code_sms(self, device_id: int) -> bool:
                self.sms_sent.append(device_id)
                return True

            def validate_2fa_code(self, code: str) -> bool:
                self.validated_push.append(code)
                self.requires_2fa = False
                self.requires_2sa = False
                return True

            def validate_2fa_code_sms(self, device_id: int, code: str) -> bool:
                self.validated_sms.append((device_id, code))
                self.requires_2fa = False
                self.requires_2sa = False
                return True

        fake = _Fake2FASession()
        engine._sessions[acct["id"]] = fake

        sms_res = engine.send_mfa_sms(acct["id"], "1")
        self.assertTrue(sms_res["ok"])
        self.assertEqual(fake.sms_sent, [1])

        res = engine.verify_mfa_code(acct["id"], "672 135")
        self.assertTrue(res["authenticated"])
        self.assertEqual(fake.validated_push, ["672135"])

    def test_crypto_vault_db_encryption_and_security_headers(self) -> None:
        import sqlite3
        from backend.crypto_vault import CryptoVault, aes_gcm_decrypt, aes_gcm_encrypt

        # 1. Verify AES-256-GCM encryption & tamper detection
        key = os.urandom(32)
        blob = aes_gcm_encrypt(key, b"super-secret-cookie", b"cookie.dat")
        self.assertNotIn(b"super-secret-cookie", blob)
        self.assertEqual(aes_gcm_decrypt(key, blob, b"cookie.dat"), b"super-secret-cookie")
        tampered = bytearray(blob)
        tampered[-1] ^= 0xFF
        with self.assertRaises(ValueError):
            aes_gcm_decrypt(key, bytes(tampered), b"cookie.dat")

        # 2. Verify cookie dir sealing shreds plaintext & restores via runtime dir
        vault = CryptoVault(self.tmp_path / "vault_box")
        plain_dir = self.tmp_path / "plain_cookies"
        sealed_dir = self.tmp_path / "sealed_cookies"
        plain_dir.mkdir()
        (plain_dir / "session.txt").write_text("TOKEN=XYZ_SECRET", encoding="utf-8")
        vault.seal_cookie_dir(sealed_dir, plain_dir)
        self.assertFalse((plain_dir / "session.txt").exists())
        vault_file = sealed_dir / "session.txt.vault"
        self.assertTrue(vault_file.is_file())
        self.assertNotIn(b"TOKEN=XYZ_SECRET", vault_file.read_bytes())
        rt = vault.unseal_to_runtime_dir(sealed_dir)
        try:
            self.assertEqual((rt / "session.txt").read_text(encoding="utf-8"), "TOKEN=XYZ_SECRET")
        finally:
            vault.wipe_runtime_dir(rt)

        # 3. Verify SQLite stores apple_id and label encrypted on disk
        self.db.upsert_account("hidden@icloud.com", label="PrivateVault")
        raw_conn = sqlite3.connect(str(self.db.db_path))
        row = raw_conn.execute("SELECT apple_id, label FROM accounts").fetchone()
        raw_conn.close()
        self.assertTrue(row[0].startswith("enc:"))
        self.assertTrue(row[1].startswith("enc:"))
        self.assertNotIn("hidden@icloud.com", row[0])
        self.assertNotIn("PrivateVault", row[1])
        self.assertEqual(self.db.get_active_account()["apple_id"], "hidden@icloud.com")

        # 4. Verify Flask security headers, cross-site blocking, HttpOnly cookie, & sanitized accounts
        app = create_app(SRC_DIR, auth_token="tok-sec")
        client = app.test_client()
        r_index = client.get("/?token=tok-sec")
        self.assertEqual(r_index.status_code, 200)
        self.assertEqual(r_index.headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(r_index.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("default-src 'self'", r_index.headers.get("Content-Security-Policy", ""))
        self.assertIn("HttpOnly", r_index.headers.get("Set-Cookie", ""))

        r_boot = client.get("/api/bootstrap")  # authenticated via HttpOnly session cookie
        self.assertEqual(r_boot.status_code, 200)
        self.assertNotIn("cookie_dir", r_boot.get_json()["accounts"][0])

        r_csrf = client.get("/api/bootstrap", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r_csrf.status_code, 403)
        r_host = client.get("/api/bootstrap", headers={"Host": "evil.example.com:80"})
        self.assertEqual(r_host.status_code, 403)

    def test_expired_url_410_gone_triggers_batch_refresh_and_succeeds(self) -> None:
        from pyicloud_ipd.exceptions import PyiCloudAPIResponseException

        t = TelemetryTracker()
        t.start_sampler()
        engine = BackupEngine(self.db, t)
        acct = self.db.upsert_account("gone410@icloud.com", label="Gone410")
        png_bytes = _make_tiny_png(self.tmp_path / "gone_sample.png")
        dt = datetime.datetime(2025, 5, 1, 12, 0, tzinfo=datetime.timezone.utc)

        class _ExpiringPhotoAsset(_FakePhotoAsset):
            def __init__(self, expired: bool) -> None:
                super().__init__("asset-410", "IMG_410.PNG", png_bytes, dt, AssetItemType.IMAGE)
                self._expired = expired

            def download(self, _session, url: str, start: int = 0):
                if self._expired:
                    raise PyiCloudAPIResponseException("Gone", "410")
                return super().download(_session, url, start=start)

        class _RefreshingAlbum:
            def __init__(self) -> None:
                self.calls = 0

            def __len__(self) -> int:
                return 1

            def __iter__(self):
                self.calls += 1
                # First iteration returns expired URL; refresh iteration returns fresh URL
                return iter([_ExpiringPhotoAsset(expired=(self.calls == 1))])

        album = _RefreshingAlbum()
        fake_icloud = _FakePyiCloudService([])
        fake_icloud.photos.private_libraries["PrimarySync"].all = album
        fake_icloud.photos.all = album

        try:
            with patch.object(engine, "_ensure_icloud_session", return_value=(acct, fake_icloud)):
                engine.start_backup(acct["id"], use_cached_plan=False)
                while engine.is_busy():
                    time.sleep(0.05)

                snap = t.snapshot()
                self.assertEqual(snap["state"], "completed")
                self.assertEqual(snap["downloaded_items"], 1)
                self.assertEqual(snap["failed_items"], 0)
                self.assertGreaterEqual(album.calls, 2)
        finally:
            t.stop_sampler()

    def test_all_libraries_scans_private_and_shared(self) -> None:
        t = TelemetryTracker()
        t.start_sampler()
        engine = BackupEngine(self.db, t)
        acct = self.db.upsert_account("shared@icloud.com", label="SharedTest")
        png_bytes = _make_tiny_png(self.tmp_path / "shared_sample.png")
        dt = datetime.datetime(2025, 6, 1, 10, 0, tzinfo=datetime.timezone.utc)

        priv_asset = _FakePhotoAsset("priv-1", "IMG_PRIV.JPG", png_bytes, dt, AssetItemType.IMAGE)
        shared_asset = _FakePhotoAsset("sh-1", "IMG_SHARED.JPG", png_bytes, dt, AssetItemType.IMAGE)
        fake_icloud = _FakePyiCloudService([priv_asset])
        fake_icloud.photos.shared_libraries = {"SharedSync-ABC": _FakeLibrary([shared_asset])}

        try:
            with patch.object(engine, "_ensure_icloud_session", return_value=(acct, fake_icloud)):
                libs_info = engine.list_libraries_and_albums(acct["id"])
                self.assertEqual(len(libs_info["libraries"]), 2)

                engine.start_dry_run(acct["id"])
                while engine.is_busy():
                    time.sleep(0.05)

                snap = t.snapshot()
                pf = snap["preflight_summary"]
                self.assertEqual(pf["total_assets"], 2)
                self.assertEqual(len(pf["libraries_breakdown"]), 2)
        finally:
            t.stop_sampler()

    def test_parallel_concurrent_downloads_and_ui_customization(self) -> None:
        t = TelemetryTracker()
        t.start_sampler()
        engine = BackupEngine(self.db, t)
        acct = self.db.upsert_account("fast@icloud.com", label="FastStream")
        dt = datetime.datetime(2025, 7, 1, 10, 0, tzinfo=datetime.timezone.utc)
        payloads = [f"ASSET_DATA_{i}_".encode() * 3000 for i in range(16)]
        assets = [
            _FakePhotoAsset(f"fast-{i}", f"IMG_{i:04d}.JPG", payloads[i], dt, AssetItemType.IMAGE)
            for i in range(16)
        ]
        fake_icloud = _FakePyiCloudService(assets)

        updated = self.db.update_settings(
            {
                "download_concurrency": 8,
                "sidebar_collapsed": True,
                "dashboard_widgets": {"progress": True, "speed_chart": False},
            }
        )
        self.assertEqual(updated["download_concurrency"], 8)
        self.assertTrue(updated["sidebar_collapsed"])
        self.assertFalse(updated["dashboard_widgets"]["speed_chart"])

        try:
            with patch.object(engine, "_ensure_icloud_session", return_value=(acct, fake_icloud)):
                engine.start_backup(acct["id"], use_cached_plan=False)
                while engine.is_busy():
                    time.sleep(0.05)

                snap = t.snapshot()
                self.assertEqual(snap["state"], "completed")
                self.assertEqual(snap["downloaded_items"], 16)
                self.assertEqual(snap["failed_items"], 0)
                self.assertEqual(len(self.db.list_synced_items(target_root=str(self.backup_dir.resolve()))), 16)
        finally:
            t.stop_sampler()

        # Verify zero emojis in UI files and account nav button removed from sidebar nav
        html = (SRC_DIR / "ui" / "index.html").read_text(encoding="utf-8")
        js = (SRC_DIR / "ui" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn('data-tab="account"', html)
        self.assertNotIn("AES-256-GCM\n", html)
        for text in (html, js):
            self.assertFalse(any(ord(ch) >= 0x2600 for ch in text))

    def test_streaming_backup_starts_before_scan_finishes_and_caches_diskutil(self) -> None:
        t = TelemetryTracker()
        t.start_sampler()
        engine = BackupEngine(self.db, t)
        acct = self.db.upsert_account("stream@icloud.com", label="StreamTest")
        dt = datetime.datetime(2025, 8, 1, 10, 0, tzinfo=datetime.timezone.utc)
        p0 = b"FIRST_ASSET_" * 200
        p1 = b"EXISTING_ASSET_" * 150
        p2 = b"SECOND_ASSET_" * 200

        # Pre-populate one file locally to exercise os.scandir dir_cache skipping
        existing_dir = self.backup_dir / "2025" / "08" / "01"
        existing_dir.mkdir(parents=True, exist_ok=True)
        (existing_dir / "IMG_EXIST.JPG").write_bytes(p1)

        first_dl_called = threading.Event()
        release_rest_of_scan = threading.Event()

        class _SignalAsset(_FakePhotoAsset):
            def download(self, _session, url: str, start: int = 0):
                first_dl_called.set()
                return super().download(_session, url, start=start)

        class _SlowPagedAlbum:
            def __len__(self) -> int:
                return 3

            def __iter__(self):
                yield _SignalAsset("s-0", "IMG_FIRST.JPG", p0, dt, AssetItemType.IMAGE)
                yield _FakePhotoAsset("s-1", "IMG_EXIST.JPG", p1, dt, AssetItemType.IMAGE)
                release_rest_of_scan.wait(timeout=3.0)
                yield _FakePhotoAsset("s-2", "IMG_SECOND.JPG", p2, dt, AssetItemType.IMAGE)

        fake_icloud = _FakePyiCloudService([])
        album = _SlowPagedAlbum()
        fake_icloud.photos.private_libraries["PrimarySync"].all = album
        fake_icloud.photos.all = album

        try:
            with patch.object(engine, "_ensure_icloud_session", return_value=(acct, fake_icloud)):
                engine.start_backup(acct["id"], use_cached_plan=False)
                # Item #0 MUST start downloading BEFORE the iterator unblocks for item #2
                self.assertTrue(
                    first_dl_called.wait(timeout=2.5),
                    "Streaming backup did not start downloading before scan finished",
                )
                release_rest_of_scan.set()
                while engine.is_busy():
                    time.sleep(0.05)

                snap = t.snapshot()
                self.assertEqual(snap["state"], "completed")
                self.assertEqual(snap["downloaded_items"], 2)
                self.assertEqual(snap["skipped_items"], 1)
                self.assertEqual(snap["failed_items"], 0)
        finally:
            release_rest_of_scan.set()
            t.stop_sampler()

        # Verify _diskutil_info 60s TTL cache prevents repeated subprocess calls per telemetry tick
        _DISKUTIL_CACHE.clear()
        fake_plist = plistlib.dumps({"VolumeName": "MockDisk", "Internal": False, "Writable": True})
        fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_plist, stderr=b"")
        with patch("backend.storage.subprocess.run", return_value=fake_proc) as mock_run:
            info1 = _diskutil_info(str(self.backup_dir))
            info2 = _diskutil_info(str(self.backup_dir))
            self.assertEqual(info1.get("VolumeName"), "MockDisk")
            self.assertEqual(info2.get("VolumeName"), "MockDisk")
            self.assertEqual(mock_run.call_count, 1)

    def test_auto_tune_drive_classification_and_api(self) -> None:
        # Verify hardware + speed classification rules across device types
        int_ssd = _classify_drive_profile(True, "Apple Fabric", True, 2400.0)
        self.assertEqual(int_ssd["device_type"], "Internal SSD")
        self.assertEqual(int_ssd["recommended_concurrency"], 8)

        ext_ssd = _classify_drive_profile(False, "USB", True, 450.0)
        self.assertEqual(ext_ssd["device_type"], "External SSD")
        self.assertEqual(ext_ssd["recommended_concurrency"], 8)

        ext_hdd = _classify_drive_profile(False, "USB", False, 105.0)
        self.assertEqual(ext_hdd["device_type"], "External USB HDD")
        self.assertEqual(ext_hdd["recommended_concurrency"], 4)

        slow_usb = _classify_drive_profile(False, "USB", False, 22.0)
        self.assertEqual(slow_usb["device_type"], "External Slow USB / SD")
        self.assertEqual(slow_usb["recommended_concurrency"], 2)

        nas = _classify_drive_profile(False, "SMB", None, 60.0)
        self.assertEqual(nas["device_type"], "Network Share")
        self.assertEqual(nas["recommended_concurrency"], 2)

        # Verify POST /api/storage/auto-tune updates DB settings & telemetry
        _AUTO_TUNE_CACHE.clear()
        app = create_app(SRC_DIR, auth_token="tune-tok")
        client = app.test_client()
        hdr = {"X-Vault-Token": "tune-tok"}
        r = client.post("/api/storage/auto-tune", headers=hdr, json={"target_dir": str(self.backup_dir), "force": True})
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertIn(body["profile"]["recommended_concurrency"], (2, 4, 6, 8))
        self.assertTrue(body["settings"]["auto_tune_concurrency"])
        self.assertEqual(body["settings"]["download_concurrency"], body["profile"]["recommended_concurrency"])

    def test_streaming_checkpoint_resume_skips_completed_offset(self) -> None:
        t = TelemetryTracker()
        t.start_sampler()
        engine = BackupEngine(self.db, t)
        acct = self.db.upsert_account("cp@icloud.com", label="CheckpointTest")
        dt = datetime.datetime(2025, 9, 1, 10, 0, tzinfo=datetime.timezone.utc)

        yielded_indices: List[int] = []

        class _OffsetAwareAlbum:
            def __init__(self, total: int = 250) -> None:
                self.total = total
                self.service_endpoint = "https://mock"
                self.list_type = "CPLAsset"
                self.obj_type = "CPLAsset"
                self.params = {}
                self.session = None
                self.name = ""
                self.query_filter = None
                self.page_size = 100
                self._zone_id = {"zoneName": "PrimarySync"}
                self.offset = 0

            def __len__(self) -> int:
                return self.total

            def __iter__(self):
                for i in range(self.offset, self.total):
                    yielded_indices.append(i)
                    yield _FakePhotoAsset(
                        f"cp-{i}", f"IMG_{i:04d}.JPG", f"CP_{i}_".encode() * 50, dt, AssetItemType.IMAGE
                    )

        # Simulate prior partial backup stopped at item 200 of 250
        settings = self.db.get_settings()
        sig = BackupEngine._filters_signature(settings)
        self.db.upsert_scan_checkpoint(
            acct["id"],
            str(self.backup_dir.resolve()),
            settings["library"],
            settings["album"],
            sig,
            lib_idx=0,
            next_offset=200,
            lib_counts=[250],
            completed=False,
        )

        album = _OffsetAwareAlbum(250)
        fake_icloud = _FakePyiCloudService([])
        fake_icloud.photos.private_libraries["PrimarySync"].all = album
        fake_icloud.photos.all = album

        # _clone_album_with_offset constructs PhotoAlbum when service_endpoint exists; patch PhotoAlbum to return _OffsetAwareAlbum
        def _fake_photo_album(*args, **kwargs):
            return _OffsetAwareAlbum(250)

        try:
            with patch.object(engine, "_ensure_icloud_session", return_value=(acct, fake_icloud)), patch(
                "backend.backup_engine.PhotoAlbum", side_effect=_fake_photo_album
            ):
                engine.start_backup(acct["id"], use_cached_plan=False)
                while engine.is_busy():
                    time.sleep(0.05)

                snap = t.snapshot()
                self.assertEqual(snap["state"], "completed")
                # Started at offset 200 - 100 safety overlap = 100, so items 0..99 were NEVER queried from CloudKit!
                self.assertTrue(yielded_indices)
                self.assertGreaterEqual(min(yielded_indices), 100)
                self.assertEqual(snap["downloaded_items"], 150)
                cp = self.db.get_scan_checkpoint(
                    acct["id"], str(self.backup_dir.resolve()), settings["library"], settings["album"], sig
                )
                self.assertIsNotNone(cp)
                self.assertTrue(cp["completed"])
        finally:
            t.stop_sampler()

    def test_app_bundle_validity(self) -> None:
        app_bundle = ROOT_DIR / "iCloud Downloader.app"
        plist_path = app_bundle / "Contents" / "Info.plist"
        exe_path = app_bundle / "Contents" / "MacOS" / "applet"
        icns_path = app_bundle / "Contents" / "Resources" / "AppIcon.icns"

        self.assertTrue(app_bundle.is_dir())
        self.assertTrue(os.access(exe_path, os.X_OK))
        self.assertTrue(icns_path.is_file() and icns_path.stat().st_size > 1000)
        plist_data = plistlib.loads(plist_path.read_bytes())
        self.assertEqual(plist_data["CFBundleExecutable"], "applet")
        self.assertEqual(plist_data["CFBundleName"], "iCloud Downloader")
        self.assertEqual(plist_data["CFBundleShortVersionString"], "1.7.0")
        self.assertTrue(plist_data["OSAAppletStayOpen"])

        # Verify Apple HIG native window/menu features, single-page Home/Settings, & UI accessibility
        html = (SRC_DIR / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn("<h1>Home</h1>", html)
        self.assertIn('id="tab-settings"', html)
        self.assertIn("btnEditLayout", html)
        self.assertIn("curFilePhaseLine", html)
        self.assertIn("Current File Transferring", html)
        self.assertNotIn('<aside class="sidebar"', html)
        native_js = (SRC_DIR / "native" / "app_window.js").read_text(encoding="utf-8")
        self.assertIn("setFrameAutosaveName", native_js)
        self.assertIn("openSettingsTab:", native_js)
        self.assertIn('"Window"', native_js)
        self.assertIn('"File"', native_js)
        self.assertNotIn("evaluateJavaScriptCompletionHandler", native_js)
        self.assertIn("dispatchNativeUiEvent", native_js)

        css = (SRC_DIR / "ui" / "styles.css").read_text(encoding="utf-8")
        self.assertIn(":focus-visible", css)
        self.assertIn("prefers-reduced-motion", css)
        self.assertIn("prefers-reduced-transparency", css)
        self.assertIn("--error-text: #991b1b", css)

        ui_js = (SRC_DIR / "ui" / "app.js").read_text(encoding="utf-8")
        self.assertIn("window.__openSettingsTab", ui_js)
        self.assertIn("handleNativeUiEvents", ui_js)
        self.assertIn("pollNativeEventsLoop", ui_js)
        self.assertIn("ArrowLeft", ui_js)
        self.assertFalse(any(ord(ch) >= 0x2600 for ch in css))
        cs = subprocess.run(
            ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app_bundle)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(cs.returncode, 0, cs.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
