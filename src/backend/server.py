"""Flask + Waitress local API and UI server for iCloud Vault."""

from __future__ import annotations

import argparse
from collections import deque
import mimetypes
import os
import secrets
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import waitress
from flask import Flask, Response, jsonify, make_response, request, send_file, send_from_directory

from .backup_engine import BackupEngine
from .gallery_and_cleaner import GalleryAndCleaner, _safe_within_root
from .scheduler import apply_automation_settings, get_automation_status
from .state_db import StateDB, normalize_target_root
from .storage import auto_tune_drive, benchmark_drive_speed, inspect_storage_path, list_storage_drives
from .telemetry import TelemetryTracker


def _parse_range_header(range_header: str, file_size: int) -> Optional[tuple[int, int]]:
    if not range_header or not range_header.startswith("bytes="):
        return None
    spec = range_header[6:].strip().split(",")[0]
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    try:
        if start_s == "":
            length = int(end_s)
            start = max(0, file_size - length)
            end = file_size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else file_size - 1
        if start > end or start >= file_size:
            return None
        return start, min(end, file_size - 1)
    except ValueError:
        return None


def _sanitize_account(acct: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not acct:
        return None
    return {k: v for k, v in acct.items() if k != "cookie_dir"}


def _sanitize_auth(auth: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(auth)
    if "account" in out:
        out["account"] = _sanitize_account(out["account"])
    return out


def create_app(src_root: Path, auth_token: str = "") -> Flask:
    ui_dir = src_root / "ui"
    db = StateDB()
    telemetry = TelemetryTracker()
    telemetry.start_sampler()
    engine = BackupEngine(db, telemetry)
    gallery = GalleryAndCleaner(db, engine)
    ui_events: deque[Dict[str, Any]] = deque(maxlen=64)
    ui_events_cond = threading.Condition(threading.Lock())

    def _drain_ui_events() -> List[Dict[str, Any]]:
        with ui_events_cond:
            if not ui_events:
                return []
            items = list(ui_events)
            ui_events.clear()
            return items

    app = Flask(__name__, static_folder=str(ui_dir), static_url_path="/static")
    app.config["VAULT_DEPS"] = {
        "db": db,
        "telemetry": telemetry,
        "engine": engine,
        "gallery": gallery,
        "src_root": src_root,
        "auth_token": auth_token,
    }

    @app.before_request
    def _security_guard() -> Optional[Response]:
        # Defend against DNS rebinding and cross-origin CSRF from other browser tabs
        host_only = (request.host or "").split(":")[0].lower()
        if host_only not in {"127.0.0.1", "localhost", "::1"}:
            return make_response(jsonify({"error": "Forbidden host"}), 403)
        fetch_site = (request.headers.get("Sec-Fetch-Site") or "").lower()
        if fetch_site == "cross-site":
            return make_response(jsonify({"error": "Cross-site requests blocked"}), 403)
        origin = request.headers.get("Origin") or ""
        if origin and not (origin.startswith("http://127.0.0.1") or origin.startswith("http://localhost")):
            return make_response(jsonify({"error": "Forbidden origin"}), 403)

        if not auth_token:
            return None
        if request.path in {"/", "/api/health"} or request.path.startswith("/static/"):
            return None
        supplied = (
            request.headers.get("X-Vault-Token")
            or request.cookies.get("vault_session")
            or request.args.get("token")
            or ""
        )
        if not secrets.compare_digest(supplied, auth_token):
            return make_response(jsonify({"error": "Unauthorized"}), 401)
        return None

    @app.after_request
    def _security_headers(resp: Response) -> Response:
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "img-src 'self' data: blob:; "
            "media-src 'self' blob:; "
            "style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'none'; "
            "form-action 'self'"
        )
        if request.path.startswith("/api/") or request.path == "/":
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
        return resp

    @app.route("/")
    def index() -> Response:
        resp = make_response(send_from_directory(str(ui_dir), "index.html"))
        supplied = request.args.get("token") or ""
        if auth_token and secrets.compare_digest(supplied, auth_token):
            resp.set_cookie(
                "vault_session",
                auth_token,
                httponly=True,
                samesite="Strict",
                path="/",
            )
        return resp

    @app.route("/api/health", methods=["GET"])
    def health() -> Response:
        return jsonify({"ok": True, "pid": os.getpid()})

    @app.route("/api/bootstrap", methods=["GET"])
    def bootstrap() -> Response:
        settings = db.get_settings()
        target_dir = settings["target_dir"]
        return jsonify(
            {
                "settings": settings,
                "storage": inspect_storage_path(target_dir),
                "drives": list_storage_drives(),
                "accounts": [_sanitize_account(a) for a in db.list_accounts()],
                "auth": _sanitize_auth(engine.get_auth_status()),
                "runs": db.list_runs(25),
                "telemetry": telemetry.snapshot(),
                "automation": get_automation_status(db),
            }
        )

    @app.route("/api/telemetry", methods=["GET"])
    def get_telemetry() -> Response:
        settings = db.get_settings()
        snap = telemetry.snapshot()
        snap["storage"] = inspect_storage_path(settings["target_dir"])
        snap["auth"] = _sanitize_auth(engine.get_auth_status())
        snap["ui_events"] = _drain_ui_events()
        return jsonify(snap)

    @app.route("/api/native/ui-event", methods=["POST"])
    def push_native_ui_event() -> Response:
        data = request.get_json(silent=True) or {}
        action = str(data.get("action") or "").strip()
        if action not in {"openSettings", "pickDestination", "folderPicked", "fileSaved"}:
            return make_response(jsonify({"error": "Invalid native UI action"}), 400)
        event: Dict[str, Any] = {"action": action}
        if "path" in data:
            event["path"] = str(data.get("path") or "")
        if "ok" in data:
            event["ok"] = bool(data.get("ok"))
        with ui_events_cond:
            ui_events.append(event)
            ui_events_cond.notify_all()
        return jsonify({"ok": True})

    @app.route("/api/native/ui-events", methods=["GET"])
    def poll_native_ui_events() -> Response:
        raw_wait = request.args.get("wait", "0")
        try:
            wait_sec = min(4.0, max(0.0, float(raw_wait)))
        except (TypeError, ValueError):
            wait_sec = 0.0
        with ui_events_cond:
            if not ui_events and wait_sec > 0.0:
                ui_events_cond.wait(timeout=wait_sec)
            items = list(ui_events)
            ui_events.clear()
        return jsonify({"events": items})

    # ------------------------------------------------------------------
    # Storage & Drives
    # ------------------------------------------------------------------
    @app.route("/api/storage/drives", methods=["GET"])
    def storage_drives() -> Response:
        return jsonify({"drives": list_storage_drives()})

    @app.route("/api/storage/inspect", methods=["POST"])
    def storage_inspect() -> Response:
        body = request.get_json(silent=True) or {}
        path = body.get("target_dir") or db.get_settings()["target_dir"]
        return jsonify(inspect_storage_path(path))

    @app.route("/api/storage/benchmark", methods=["POST"])
    def storage_benchmark() -> Response:
        body = request.get_json(silent=True) or {}
        path = body.get("target_dir") or db.get_settings()["target_dir"]
        size_mb = max(8, min(128, int(body.get("size_mb", 32))))
        try:
            res = benchmark_drive_speed(path, size_mb=size_mb)
            telemetry.set_drive_benchmark(res)
            telemetry.log(
                "info",
                f"Drive benchmark on {res['volume_name']}: Write {res['write_mbytes_s']} MB/s, Read {res['read_mbytes_s']} MB/s",
            )
            return jsonify(res)
        except Exception as exc:
            return make_response(jsonify({"error": str(exc)}), 400)

    @app.route("/api/storage/auto-tune", methods=["POST"])
    def storage_auto_tune() -> Response:
        body = request.get_json(silent=True) or {}
        path = body.get("target_dir") or db.get_settings()["target_dir"]
        force = bool(body.get("force", True))
        try:
            profile = auto_tune_drive(path, measure_speed=True, force=force)
            updated = db.update_settings(
                {
                    "auto_tune_concurrency": True,
                    "download_concurrency": profile["recommended_concurrency"],
                }
            )
            if profile.get("write_mbytes_s") is not None:
                telemetry.set_drive_benchmark(
                    {
                        "volume_name": profile["volume_name"],
                        "mount_point": profile["mount_point"],
                        "test_size_mb": 8,
                        "write_mbytes_s": profile["write_mbytes_s"],
                        "read_mbytes_s": profile["read_mbytes_s"],
                        "tested_at": profile["tested_at"],
                    }
                )
            speed_note = f", {profile['write_mbytes_s']} MB/s write" if profile.get("write_mbytes_s") else ""
            telemetry.log(
                "info",
                f"Auto-tuned {profile['volume_name']} ({profile['device_type']}, {profile['protocol']}{speed_note}): "
                f"{profile['recommended_concurrency']} parallel streams",
            )
            return jsonify(
                {
                    "profile": profile,
                    "settings": updated,
                    "storage": inspect_storage_path(updated["target_dir"]),
                }
            )
        except Exception as exc:
            return make_response(jsonify({"error": str(exc)}), 400)

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    @app.route("/api/settings", methods=["POST"])
    def update_settings() -> Response:
        body = request.get_json(silent=True) or {}
        updated = db.update_settings(body)
        if "bandwidth_limit_mbps" in body:
            engine.update_live_bandwidth_limit(float(updated.get("bandwidth_limit_mbps") or 0.0))
        auto_tune_profile = None
        if (
            "target_dir" in body
            and "download_concurrency" not in body
            and updated.get("auto_tune_concurrency", True)
        ):
            try:
                auto_tune_profile = auto_tune_drive(updated["target_dir"], measure_speed=True)
                rec = int(auto_tune_profile["recommended_concurrency"])
                if rec != updated.get("download_concurrency"):
                    updated = db.update_settings({"download_concurrency": rec})
            except Exception:
                auto_tune_profile = None
        resp_body: Dict[str, Any] = {
            "settings": updated,
            "storage": inspect_storage_path(updated["target_dir"]),
        }
        if auto_tune_profile is not None:
            resp_body["auto_tune"] = auto_tune_profile
        return jsonify(resp_body)

    # ------------------------------------------------------------------
    # Multi-Account & 2FA
    # ------------------------------------------------------------------
    @app.route("/api/accounts", methods=["GET"])
    def list_accounts() -> Response:
        return jsonify(
            {
                "accounts": [_sanitize_account(a) for a in db.list_accounts()],
                "auth": _sanitize_auth(engine.get_auth_status()),
            }
        )

    @app.route("/api/accounts/auth", methods=["POST"])
    def auth_account() -> Response:
        body = request.get_json(silent=True) or {}
        try:
            res = engine.authenticate_account(
                apple_id=body.get("apple_id", ""),
                password=body.get("password"),
                domain=body.get("domain", "com"),
                adp_web_access=bool(body.get("adp_web_access", False)),
                save_in_keychain=True,
                label=body.get("label", ""),
                bandwidth_limit_mbps=float(body.get("bandwidth_limit_mbps", 0.0) or 0.0),
                default_library=body.get("default_library", "PrimarySync"),
            )
            return jsonify({"accounts": [_sanitize_account(a) for a in db.list_accounts()], **_sanitize_auth(res)})
        except Exception as exc:
            return make_response(jsonify({"error": str(exc)}), 400)

    @app.route("/api/accounts/mfa", methods=["POST"])
    def verify_mfa() -> Response:
        body = request.get_json(silent=True) or {}
        acct_id = int(body.get("account_id") or (db.get_active_account() or {}).get("id") or 0)
        res = engine.verify_mfa_code(
            account_id=acct_id,
            code=body.get("code", ""),
            sms_device_id=body.get("sms_device_id"),
        )
        return jsonify({"accounts": [_sanitize_account(a) for a in db.list_accounts()], **_sanitize_auth(res)})

    @app.route("/api/accounts/sms", methods=["POST"])
    def send_sms() -> Response:
        body = request.get_json(silent=True) or {}
        acct_id = int(body.get("account_id") or (db.get_active_account() or {}).get("id") or 0)
        return jsonify(engine.send_mfa_sms(acct_id, body.get("device_id")))

    @app.route("/api/accounts/activate", methods=["POST"])
    def activate_account() -> Response:
        body = request.get_json(silent=True) or {}
        acct_id = int(body["account_id"])
        acct = db.set_active_account(acct_id)
        if not acct:
            return make_response(jsonify({"error": "Account not found"}), 404)
        return jsonify(
            {
                "account": _sanitize_account(acct),
                "accounts": [_sanitize_account(a) for a in db.list_accounts()],
                "auth": _sanitize_auth(engine.get_auth_status(acct_id)),
            }
        )

    @app.route("/api/accounts/<int:account_id>", methods=["DELETE"])
    def remove_account(account_id: int) -> Response:
        db.delete_account(account_id)
        return jsonify(
            {
                "accounts": [_sanitize_account(a) for a in db.list_accounts()],
                "auth": _sanitize_auth(engine.get_auth_status()),
            }
        )

    @app.route("/api/icloud/libraries", methods=["GET"])
    def icloud_libraries() -> Response:
        try:
            return jsonify(engine.list_libraries_and_albums())
        except Exception as exc:
            return make_response(jsonify({"error": str(exc)}), 400)

    # ------------------------------------------------------------------
    # Backup Controls & Runs
    # ------------------------------------------------------------------
    @app.route("/api/backup/dry-run", methods=["POST"])
    def backup_dry_run() -> Response:
        res = engine.start_dry_run()
        return jsonify(res) if res.get("ok") else make_response(jsonify(res), 400)

    @app.route("/api/backup/start", methods=["POST"])
    def backup_start() -> Response:
        body = request.get_json(silent=True) or {}
        res = engine.start_backup(
            use_cached_plan=bool(body.get("use_cached_plan", False)),
            force_full_rescan=bool(body.get("force_full_rescan", False)),
        )
        return jsonify(res) if res.get("ok") else make_response(jsonify(res), 400)

    @app.route("/api/backup/reset-checkpoint", methods=["POST"])
    def backup_reset_checkpoint() -> Response:
        cleared = db.clear_scan_checkpoints()
        telemetry.log("info", "Scan checkpoint reset — next backup will scan from item #1.")
        return jsonify({"ok": True, "cleared": cleared})

    @app.route("/api/backup/pause", methods=["POST"])
    def backup_pause() -> Response:
        engine.pause()
        return jsonify({"ok": True})

    @app.route("/api/backup/resume", methods=["POST"])
    def backup_resume() -> Response:
        engine.resume()
        return jsonify({"ok": True})

    @app.route("/api/backup/cancel", methods=["POST"])
    def backup_cancel() -> Response:
        engine.cancel()
        return jsonify({"ok": True})

    @app.route("/api/backup/retry-failed", methods=["POST"])
    def backup_retry_failed() -> Response:
        res = engine.start_retry_failed()
        return jsonify(res) if res.get("ok") else make_response(jsonify(res), 400)

    @app.route("/api/runs", methods=["GET"])
    def get_runs() -> Response:
        return jsonify({"runs": db.list_runs(50)})

    # ------------------------------------------------------------------
    # Integrity Verification & Reports
    # ------------------------------------------------------------------
    @app.route("/api/verify/audit", methods=["POST"])
    def verify_audit() -> Response:
        body = request.get_json(silent=True) or {}
        settings = db.get_settings()
        target_dir = body.get("target_dir") or settings["target_dir"]
        compute_hashes = bool(body.get("compute_hashes", True))
        try:
            res = gallery.run_integrity_audit(target_dir, compute_hashes=compute_hashes)
            telemetry.log(
                "info",
                f"Integrity audit: {res['verified_ok']}/{res['total_checked']} verified OK, "
                f"{res['missing_count']} missing, {res['size_mismatch_count']} size mismatch.",
            )
            return jsonify(res)
        except Exception as exc:
            return make_response(jsonify({"error": str(exc)}), 400)

    @app.route("/api/verify/failed", methods=["GET"])
    def verify_failed() -> Response:
        settings = db.get_settings()
        return jsonify({"failed_items": db.get_failed_items(target_root=normalize_target_root(settings["target_dir"]))})

    @app.route("/api/report/export", methods=["GET"])
    def report_export() -> Response:
        settings = db.get_settings()
        fmt = request.args.get("format", "csv")
        filename, mime, content = gallery.export_manifest(settings["target_dir"], fmt=fmt)
        if request.args.get("raw") == "1":
            return jsonify({"filename": filename, "mime": mime, "content": content})
        resp = make_response(content)
        resp.headers["Content-Type"] = f"{mime}; charset=utf-8"
        resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return resp

    # ------------------------------------------------------------------
    # In-App Gallery & Safe Space Saver
    # ------------------------------------------------------------------
    @app.route("/api/gallery/items", methods=["GET"])
    def gallery_items() -> Response:
        settings = db.get_settings()
        media_filter = request.args.get("filter", "all")
        query = request.args.get("q", "")
        limit = max(1, min(500, int(request.args.get("limit", 120))))
        offset = max(0, int(request.args.get("offset", 0)))
        return jsonify(gallery.list_gallery_items(settings["target_dir"], media_filter, query, limit, offset))

    @app.route("/api/gallery/thumb", methods=["GET"])
    def gallery_thumb() -> Response:
        settings = db.get_settings()
        rel_path = request.args.get("path", "")
        thumb = gallery.get_or_create_thumbnail(settings["target_dir"], rel_path)
        if not thumb or not thumb.is_file():
            return make_response("Not found", 404)
        return send_file(str(thumb), mimetype="image/jpeg")

    @app.route("/api/gallery/media", methods=["GET"])
    def gallery_media() -> Response:
        settings = db.get_settings()
        rel_path = request.args.get("path", "")
        full = _safe_within_root(
            os.path.join(os.path.expanduser(settings["target_dir"]), rel_path),
            settings["target_dir"],
        )
        if not full or not full.is_file():
            return make_response("Not found", 404)

        mime, _ = mimetypes.guess_type(str(full))
        mime = mime or "application/octet-stream"
        file_size = full.stat().st_size
        range_hdr = request.headers.get("Range")
        byte_range = _parse_range_header(range_hdr or "", file_size)
        if byte_range:
            start, end = byte_range
            length = end - start + 1

            def _stream_slice() -> Any:
                remaining = length
                with open(full, "rb") as f:
                    f.seek(start)
                    while remaining > 0:
                        chunk = f.read(min(262144, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk

            resp = Response(_stream_slice(), status=206, mimetype=mime, direct_passthrough=True)
            resp.headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
            resp.headers["Accept-Ranges"] = "bytes"
            resp.headers["Content-Length"] = str(length)
            return resp
        resp = send_file(str(full), mimetype=mime)
        resp.headers["Accept-Ranges"] = "bytes"
        return resp

    @app.route("/api/space-saver/preview", methods=["POST"])
    def space_saver_preview() -> Response:
        body = request.get_json(silent=True) or {}
        try:
            res = gallery.preview_space_saver(
                older_than_days=int(body.get("older_than_days", 90)),
                limit=int(body.get("limit", 200)),
            )
            return jsonify(res)
        except Exception as exc:
            return make_response(jsonify({"error": str(exc)}), 400)

    @app.route("/api/space-saver/execute", methods=["POST"])
    def space_saver_execute() -> Response:
        body = request.get_json(silent=True) or {}
        res = gallery.execute_space_saver(
            confirmation_token=body.get("confirmation_token", ""),
            typed_count=body.get("typed_count", ""),
        )
        return jsonify(res) if res.get("ok") else make_response(jsonify(res), 400)

    # ------------------------------------------------------------------
    # Automation (Schedule & Drive Mount Trigger)
    # ------------------------------------------------------------------
    @app.route("/api/automation", methods=["GET", "POST"])
    def automation() -> Response:
        if request.method == "GET":
            return jsonify(get_automation_status(db))
        body = request.get_json(silent=True) or {}
        try:
            return jsonify(apply_automation_settings(db, body, src_root))
        except Exception as exc:
            return make_response(jsonify({"error": str(exc)}), 400)

    return app


def _watch_parent_pid(parent_pid: int, engine: BackupEngine, telemetry: TelemetryTracker) -> None:
    """Exit cleanly if the native GUI parent process closes."""
    while True:
        time.sleep(1.5)
        try:
            os.kill(parent_pid, 0)
        except OSError:
            engine.cancel()
            engine.cleanup_sessions()
            telemetry.stop_sampler()
            os._exit(0)


def main() -> int:
    parser = argparse.ArgumentParser(description="iCloud Vault Backend Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=51888)
    parser.add_argument("--port-file", default="")
    parser.add_argument("--token", default=os.environ.get("ICLOUD_VAULT_TOKEN", ""))
    parser.add_argument("--parent-pid", type=int, default=0)
    args = parser.parse_args()

    src_root = Path(__file__).resolve().parents[1]
    app = create_app(src_root, auth_token=args.token)
    deps = app.config["VAULT_DEPS"]

    if args.parent_pid > 1:
        t = threading.Thread(
            target=_watch_parent_pid,
            args=(args.parent_pid, deps["engine"], deps["telemetry"]),
            daemon=True,
        )
        t.start()

    def _handle_sig(_signum: int, _frame: Any) -> None:
        deps["engine"].cancel()
        deps["engine"].cleanup_sessions()
        deps["telemetry"].stop_sampler()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    srv = waitress.create_server(app, host=args.host, port=args.port, threads=8)
    if args.port_file:
        pf = Path(args.port_file)
        tmp_pf = pf.with_suffix(".tmp")
        tmp_pf.write_text(str(srv.effective_port), encoding="utf-8")
        tmp_pf.replace(pf)
    srv.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
