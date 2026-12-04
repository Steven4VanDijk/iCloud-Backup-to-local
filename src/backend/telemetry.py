"""Real-time network, disk write speed, progress %, elapsed time, and ETA telemetry."""

from __future__ import annotations

import collections
import subprocess
import threading
import time
from typing import Any, Deque, Dict, List, Optional


def _sample_system_net_rx_bytes() -> Optional[int]:
    """Read cumulative non-loopback RX bytes on macOS via netstat -ib."""
    try:
        proc = subprocess.run(
            ["/usr/sbin/netstat", "-ib"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if proc.returncode != 0:
            return None
        total_ibytes = 0
        seen_ifaces = set()
        for line in proc.stdout.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 10:
                continue
            iface = parts[0]
            if iface.startswith("lo") or iface.startswith("gif") or iface.startswith("stf"):
                continue
            # <Link#N> rows contain physical byte counters at index 6 (or 9 depending on Address col)
            if "<Link#" not in line:
                continue
            if iface in seen_ifaces:
                continue
            seen_ifaces.add(iface)
            # Standard netstat -ib Link row: Name Mtu Network Address Ipkts Ierrs Ibytes Opkts Oerrs Obytes
            # When Address (MAC) is absent, Network=<Link#..> and Ibytes shifts by 1
            try:
                if parts[3].startswith("<Link#"):
                    ibytes = int(parts[6])
                else:
                    # parts[2] == <Link#..>, check whether MAC address is present
                    ibytes = int(parts[6] if parts[4].isdigit() and parts[5].isdigit() else parts[5])
                total_ibytes += ibytes
            except (ValueError, IndexError):
                continue
        return total_ibytes
    except (OSError, subprocess.SubprocessError):
        return None


class TelemetryTracker:
    """Thread-safe tracker for backup progress, speeds, elapsed time, and ETA."""

    def __init__(self, max_history: int = 120, max_logs: int = 250) -> None:
        self._lock = threading.RLock()
        self._max_history = max_history
        self._history: Deque[Dict[str, Any]] = collections.deque(maxlen=max_history)
        self._logs: Deque[Dict[str, Any]] = collections.deque(maxlen=max_logs)
        self._stop_event = threading.Event()
        self._sampler_thread: Optional[threading.Thread] = None

        self._last_sys_rx: Optional[int] = None
        self._last_sys_ts: float = time.monotonic()
        self._sys_net_rx_mbytes_s: float = 0.0

        self.reset()
        self._last_drive_benchmark: Optional[Dict[str, Any]] = None

    def reset(self) -> None:
        with self._lock:
            self.state: str = "idle"  # idle | authenticating | need_mfa | scanning | running | paused | completed | error | cancelled
            self.mode: str = "backup"  # backup | dry_run | retry | verify
            self.phase_detail: str = "Ready to start"
            self.error_message: str = ""

            self.total_items: int = 0
            self.completed_items: int = 0
            self.downloaded_items: int = 0
            self.skipped_items: int = 0
            self.failed_items: int = 0
            self.streaming_scan_active: bool = False
            self.library_total_items: int = 0
            self.scanned_library_assets: int = 0
            self.stream_resume_offset: int = 0

            self.total_bytes: int = 0
            self.completed_bytes: int = 0  # includes already-existing skipped bytes when dry-run mapped
            self.download_target_bytes: int = 0
            self.downloaded_bytes: int = 0

            self.current_file: str = ""
            self.current_file_type: str = ""
            self.current_file_bytes: int = 0
            self.current_file_total: int = 0
            self._active_transfers: Dict[int, Dict[str, Any]] = {}

            # Instantaneous / smoothed throughput
            self._interval_net_bytes: int = 0
            self._interval_disk_bytes: int = 0
            self._last_sample_ts: float = time.monotonic()

            self.net_mbytes_s: float = 0.0
            self.net_mbps: float = 0.0
            self.net_ema_bytes_s: float = 0.0
            self._eta_ema_bytes_s: float = 0.0
            self._eta_window: Deque[int] = collections.deque(maxlen=120)
            self._eta_displayed_s: Optional[float] = None
            self._eta_last_update_mono: float = 0.0
            self._eta_anchor_s: Optional[float] = None
            self._eta_anchor_mono: float = 0.0
            self._eta_was_scanning: bool = False
            self.peak_net_mbytes_s: float = 0.0

            self.disk_write_mbytes_s: float = 0.0
            self.disk_ema_bytes_s: float = 0.0
            self.peak_disk_mbytes_s: float = 0.0

            # Elapsed time tracking (pauses cleanly when paused or waiting for MFA)
            self._active_elapsed_s: float = 0.0
            self._active_started_mono: Optional[float] = None
            self._dl_elapsed_s: float = 0.0
            self._dl_started_mono: Optional[float] = None
            self.started_wall_ts: Optional[float] = None
            self.finished_wall_ts: Optional[float] = None

            self.preflight_summary: Optional[Dict[str, Any]] = None
            self._history.clear()

    def start_sampler(self) -> None:
        if self._sampler_thread and self._sampler_thread.is_alive():
            return
        self._stop_event.clear()
        self._sampler_thread = threading.Thread(
            target=self._sample_loop, name="telemetry-sampler", daemon=True
        )
        self._sampler_thread.start()

    def stop_sampler(self) -> None:
        self._stop_event.set()

    def _sample_loop(self) -> None:
        while not self._stop_event.wait(1.0):
            self._tick_one_second()

    def _tick_one_second(self) -> None:
        sys_rx = _sample_system_net_rx_bytes()
        now = time.monotonic()

        with self._lock:
            if sys_rx is not None:
                dt_sys = max(0.1, now - self._last_sys_ts)
                if self._last_sys_rx is not None and sys_rx >= self._last_sys_rx:
                    self._sys_net_rx_mbytes_s = ((sys_rx - self._last_sys_rx) / (1024 * 1024)) / dt_sys
                self._last_sys_rx = sys_rx
                self._last_sys_ts = now

            dt = max(0.2, now - self._last_sample_ts)
            raw_net_bytes = self._interval_net_bytes
            net_bps = raw_net_bytes / dt
            disk_bps = self._interval_disk_bytes / dt
            self._interval_net_bytes = 0
            self._interval_disk_bytes = 0
            self._last_sample_ts = now

            if self.state == "running":
                self.net_mbytes_s = net_bps / (1024 * 1024)
                self.net_mbps = (net_bps * 8.0) / 1_000_000.0
                self.disk_write_mbytes_s = disk_bps / (1024 * 1024)

                alpha = 0.35
                if net_bps > 0 or self.net_ema_bytes_s == 0:
                    self.net_ema_bytes_s = (
                        net_bps if self.net_ema_bytes_s == 0 else alpha * net_bps + (1 - alpha) * self.net_ema_bytes_s
                    )
                else:
                    self.net_ema_bytes_s *= 0.85

                # Include 0-byte inter-file gaps in 120s window for true wall-clock ETA throughput
                self._eta_window.append(raw_net_bytes)
                eta_alpha = 0.04
                self._eta_ema_bytes_s = (
                    net_bps if self._eta_ema_bytes_s == 0 else eta_alpha * net_bps + (1 - eta_alpha) * self._eta_ema_bytes_s
                )

                if disk_bps > 0 or self.disk_ema_bytes_s == 0:
                    self.disk_ema_bytes_s = (
                        disk_bps if self.disk_ema_bytes_s == 0 else alpha * disk_bps + (1 - alpha) * self.disk_ema_bytes_s
                    )
                else:
                    self.disk_ema_bytes_s *= 0.85

                self.peak_net_mbytes_s = max(self.peak_net_mbytes_s, self.net_mbytes_s)
                self.peak_disk_mbytes_s = max(self.peak_disk_mbytes_s, self.disk_write_mbytes_s)

                self._history.append(
                    {
                        "ts": time.time(),
                        "net_mbytes_s": round(self.net_mbytes_s, 3),
                        "net_mbps": round(self.net_mbps, 2),
                        "sys_net_mbytes_s": round(self._sys_net_rx_mbytes_s, 3),
                        "disk_mbytes_s": round(self.disk_write_mbytes_s, 3),
                        "progress_pct": round(self._compute_progress_percent(), 2),
                    }
                )
            else:
                self.net_mbytes_s = 0.0
                self.net_mbps = 0.0
                self.disk_write_mbytes_s = 0.0

    def set_state(self, new_state: str, detail: str = "", error: str = "") -> None:
        now = time.monotonic()
        with self._lock:
            was_active = self._active_started_mono is not None
            should_be_active = new_state in {"scanning", "running"}

            if was_active and not should_be_active:
                self._active_elapsed_s += max(0.0, now - self._active_started_mono)
                self._active_started_mono = None
            elif not was_active and should_be_active:
                if self.started_wall_ts is None:
                    self.started_wall_ts = time.time()
                self._active_started_mono = now

            was_dl = self._dl_started_mono is not None
            should_be_dl = new_state == "running"
            if was_dl and not should_be_dl:
                self._dl_elapsed_s += max(0.0, now - self._dl_started_mono)
                self._dl_started_mono = None
            elif not was_dl and should_be_dl:
                self._dl_started_mono = now

            if new_state in {"completed", "error", "cancelled"}:
                self.finished_wall_ts = time.time()

            self.state = new_state
            if detail:
                self.phase_detail = detail
            if error:
                self.error_message = error
            elif new_state != "error":
                self.error_message = ""

    def add_network_bytes(self, count: int) -> None:
        if count <= 0:
            return
        with self._lock:
            self._interval_net_bytes += count
            self.downloaded_bytes += count
            self.current_file_bytes += count

    def add_disk_bytes(self, count: int) -> None:
        if count <= 0:
            return
        with self._lock:
            self._interval_disk_bytes += count

    def set_current_file(self, filename: str, media_type: str, total_bytes: int, initial_offset: int = 0) -> None:
        with self._lock:
            self.current_file = filename
            self.current_file_type = media_type
            self.current_file_bytes = initial_offset
            self.current_file_total = max(0, total_bytes)

    def start_file_transfer(
        self, task_idx: int, filename: str, media_type: str, total_bytes: int, initial_offset: int = 0
    ) -> None:
        with self._lock:
            self._active_transfers[task_idx] = {
                "filename": filename,
                "media_type": media_type,
                "bytes": initial_offset,
                "total": max(0, total_bytes),
            }
            self._sync_primary_transfer()

    def add_transfer_bytes(self, task_idx: int, count: int) -> None:
        if count <= 0:
            return
        with self._lock:
            self._interval_net_bytes += count
            self.downloaded_bytes += count
            entry = self._active_transfers.get(task_idx)
            if entry is not None:
                entry["bytes"] += count
            self._sync_primary_transfer()

    def finish_file_transfer(self, task_idx: int) -> None:
        with self._lock:
            self._active_transfers.pop(task_idx, None)
            self._sync_primary_transfer()

    def _sync_primary_transfer(self) -> None:
        if not self._active_transfers:
            return
        # Show the largest/first active stream cleanly
        first = next(iter(self._active_transfers.values()))
        extra = len(self._active_transfers) - 1
        self.current_file = f"{first['filename']} (+{extra} parallel)" if extra > 0 else first["filename"]
        self.current_file_type = first["media_type"]
        self.current_file_bytes = first["bytes"]
        self.current_file_total = first["total"]

    def log(self, level: str, message: str) -> None:
        with self._lock:
            self._logs.append(
                {
                    "ts": time.time(),
                    "level": level.upper(),
                    "message": message,
                }
            )

    def set_drive_benchmark(self, bench: Dict[str, Any]) -> None:
        with self._lock:
            self._last_drive_benchmark = bench

    def _compute_elapsed_seconds(self) -> float:
        elapsed = self._active_elapsed_s
        if self._active_started_mono is not None:
            elapsed += max(0.0, time.monotonic() - self._active_started_mono)
        return elapsed

    def _effective_download_target_bytes(self) -> int:
        if (
            self.streaming_scan_active
            and self.library_total_items > 0
            and self.scanned_library_assets > self.stream_resume_offset
            and self.download_target_bytes > 0
        ):
            newly_scanned = max(1, self.scanned_library_assets - self.stream_resume_offset)
            remaining_to_scan = max(newly_scanned, self.library_total_items - self.stream_resume_offset)
            projected = int(
                self.download_target_bytes
                * (remaining_to_scan / newly_scanned)
            )
            return max(self.download_target_bytes, projected)
        return self.download_target_bytes

    def _compute_progress_percent(self) -> float:
        if self.state == "completed":
            return 100.0
        target_bytes = self._effective_download_target_bytes()
        if target_bytes > 0:
            pct = (self.downloaded_bytes / target_bytes) * 100.0
            return min(99.9 if self.state == "running" else 100.0, max(0.0, pct))
        if self.streaming_scan_active and self.library_total_items > 0:
            pct = (self.scanned_library_assets / self.library_total_items) * 100.0
            return min(99.5 if self.state == "running" else 100.0, max(0.0, pct))
        if self.total_items > 0:
            pct = (self.completed_items / self.total_items) * 100.0
            return min(99.9 if self.state == "running" else 100.0, max(0.0, pct))
        return 0.0

    def _compute_download_elapsed_seconds(self) -> float:
        elapsed = self._dl_elapsed_s
        if self._dl_started_mono is not None:
            elapsed += max(0.0, time.monotonic() - self._dl_started_mono)
        return elapsed

    def _compute_eta_seconds(self, elapsed: float) -> Optional[float]:
        if self.state in {"idle", "completed", "cancelled", "error"}:
            return 0.0 if self.state == "completed" else None
        now_m = time.monotonic()
        if self.state != "running":
            if self._eta_anchor_s is not None:
                self._eta_anchor_s = float(
                    max(0, int(self._eta_anchor_s) - int(max(0.0, now_m - self._eta_anchor_mono)))
                )
                self._eta_anchor_mono = now_m
            return self._eta_anchor_s

        dl_elapsed = self._compute_download_elapsed_seconds()
        newly_scanned = max(0, self.scanned_library_assets - self.stream_resume_offset)
        remaining_total = max(1, self.library_total_items - self.stream_resume_offset)
        if self.streaming_scan_active and newly_scanned < min(150, remaining_total):
            return self._eta_anchor_s
        if self.streaming_scan_active and dl_elapsed < 10.0 and self._eta_ema_bytes_s <= 1024:
            return self._eta_anchor_s

        raw_eta: Optional[float] = None
        target_bytes = self._effective_download_target_bytes()
        if target_bytes > 0:
            remaining_bytes = max(0, target_bytes - self.downloaded_bytes)
            if remaining_bytes == 0:
                return 0.0
            if dl_elapsed < 8.0 and self._eta_ema_bytes_s <= 1024:
                return None
            win_rate = (sum(self._eta_window) / len(self._eta_window)) if self._eta_window else 0.0
            cum_rate = (self.downloaded_bytes / dl_elapsed) if dl_elapsed > 1.0 and self.downloaded_bytes > 0 else 0.0
            slow_rate = max(win_rate, self._eta_ema_bytes_s) if win_rate <= 0 else (0.7 * win_rate + 0.3 * self._eta_ema_bytes_s)
            if slow_rate > 1024 and cum_rate > 1024:
                rate = 0.5 * slow_rate + 0.5 * cum_rate
            else:
                rate = max(slow_rate, cum_rate)
            if rate > 1024:
                raw_eta = remaining_bytes / rate
        elif self.streaming_scan_active and newly_scanned > 0 and dl_elapsed >= 5.0:
            scan_rate = newly_scanned / dl_elapsed
            if scan_rate > 0:
                raw_eta = max(0, self.library_total_items - self.scanned_library_assets) / scan_rate
        elif self.total_items > 0 and self.completed_items > 0 and dl_elapsed >= 8.0:
            remaining_items = max(0, self.total_items - self.completed_items)
            item_rate = self.completed_items / dl_elapsed
            if item_rate > 0:
                raw_eta = remaining_items / item_rate

        current_live: Optional[float] = None
        if self._eta_anchor_s is not None:
            current_live = float(max(0, int(self._eta_anchor_s) - int(max(0.0, now_m - self._eta_anchor_mono))))

        if raw_eta is None:
            return current_live

        just_finished_scan = self._eta_was_scanning and not self.streaming_scan_active
        self._eta_was_scanning = self.streaming_scan_active

        # Re-anchor smoothly every 10s (or when scan ends) while counting down 1s at a time in between
        if self._eta_anchor_s is None:
            self._eta_anchor_s = float(max(0.0, round(raw_eta)))
            self._eta_anchor_mono = now_m
            self._eta_last_update_mono = now_m
            return self._eta_anchor_s

        if just_finished_scan or (now_m - self._eta_last_update_mono) >= 10.0:
            base = current_live if current_live is not None else self._eta_anchor_s
            max_pct = 0.20 if just_finished_scan else 0.04
            lo = max(0.0, base * (1.0 - max_pct) - 3.0)
            hi = base * (1.0 + max_pct) + 3.0
            candidate = max(lo, min(hi, raw_eta))
            self._eta_anchor_s = float(max(0.0, round(candidate)))
            self._eta_anchor_mono = now_m
            self._eta_last_update_mono = now_m
            return self._eta_anchor_s

        return current_live

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            elapsed = self._compute_elapsed_seconds()
            eta = self._compute_eta_seconds(elapsed)
            progress_pct = self._compute_progress_percent()
            items_pct = (
                round((self.completed_items / self.total_items) * 100.0, 2)
                if self.total_items > 0
                else (100.0 if self.state == "completed" else 0.0)
            )
            file_pct = (
                round(min(100.0, (self.current_file_bytes / self.current_file_total) * 100.0), 1)
                if self.current_file_total > 0
                else 0.0
            )
            avg_net_mbps = (
                ((self.downloaded_bytes * 8.0) / 1_000_000.0) / elapsed
                if elapsed > 0.5 and self.downloaded_bytes > 0
                else 0.0
            )
            avg_disk_mbytes_s = (
                (self.downloaded_bytes / (1024 * 1024)) / elapsed
                if elapsed > 0.5 and self.downloaded_bytes > 0
                else 0.0
            )
            return {
                "state": self.state,
                "mode": self.mode,
                "phase_detail": self.phase_detail,
                "error_message": self.error_message,
                "progress_percent": round(progress_pct, 2),
                "items_percent": items_pct,
                "total_items": self.total_items,
                "completed_items": self.completed_items,
                "downloaded_items": self.downloaded_items,
                "skipped_items": self.skipped_items,
                "failed_items": self.failed_items,
                "streaming_scan_active": self.streaming_scan_active,
                "library_total_items": self.library_total_items,
                "scanned_library_assets": self.scanned_library_assets,
                "total_bytes": self.total_bytes,
                "download_target_bytes": self.download_target_bytes,
                "downloaded_bytes": self.downloaded_bytes,
                "current_file": self.current_file,
                "current_file_type": self.current_file_type,
                "current_file_bytes": self.current_file_bytes,
                "current_file_total": self.current_file_total,
                "current_file_percent": file_pct,
                "active_streams": len(self._active_transfers),
                "net_mbytes_s": round(self.net_mbytes_s, 2),
                "net_mbps": round(self.net_mbps, 2),
                "sys_net_mbytes_s": round(self._sys_net_rx_mbytes_s, 2),
                "avg_net_mbps": round(avg_net_mbps, 2),
                "peak_net_mbytes_s": round(self.peak_net_mbytes_s, 2),
                "disk_write_mbytes_s": round(self.disk_write_mbytes_s, 2),
                "avg_disk_mbytes_s": round(avg_disk_mbytes_s, 2),
                "peak_disk_mbytes_s": round(self.peak_disk_mbytes_s, 2),
                "elapsed_seconds": round(elapsed, 1),
                "eta_seconds": round(eta, 1) if eta is not None else None,
                "started_wall_ts": self.started_wall_ts,
                "finished_wall_ts": self.finished_wall_ts,
                "preflight_summary": self.preflight_summary,
                "last_drive_benchmark": self._last_drive_benchmark,
                "history": list(self._history),
                "logs": list(self._logs)[-80:],
            }
