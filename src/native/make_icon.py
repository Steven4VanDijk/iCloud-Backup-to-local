"""Generate a crisp macOS .icns application icon for iCloud Vault with zero external deps."""

from __future__ import annotations

import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path


def _write_png_rgba(path: Path, width: int, height: int, pixels: bytes) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)

    raw_rows = bytearray()
    stride = width * 4
    for y in range(height):
        raw_rows.append(0)
        raw_rows.extend(pixels[y * stride : (y + 1) * stride])

    ihdr = struct.pack("!IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")
    path.write_bytes(png)


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    t = _clamp((x - edge0) / (edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def _sd_rounded_box(px: float, py: float, bx: float, by: float, r: float) -> float:
    dx = abs(px) - bx + r
    dy = abs(py) - by + r
    return math.hypot(max(dx, 0.0), max(dy, 0.0)) + min(max(dx, dy), 0.0) - r


def _sd_circle(px: float, py: float, cx: float, cy: float, r: float) -> float:
    return math.hypot(px - cx, py - cy) - r


def render_icon_png(out_png: Path, size: int = 512) -> None:
    buf = bytearray(size * size * 4)
    inv = 2.0 / size

    for y in range(size):
        ny = y * inv - 1.0
        for x in range(size):
            nx = x * inv - 1.0

            # Outer macOS rounded-square squircle silhouette
            d_box = _sd_rounded_box(nx, ny, 0.86, 0.86, 0.24)
            alpha_box = 1.0 - _smoothstep(-0.01, 0.01, d_box)
            if alpha_box <= 0.001:
                continue

            # Deep ocean-to-cobalt-to-sky gradient background
            g_t = _clamp((nx + ny + 1.6) / 3.2)
            bg_r = 14 + g_t * 22
            bg_g = 62 + g_t * 95
            bg_b = 158 + g_t * 88

            # Subtle radial glow behind cloud
            glow = math.exp(-((nx * nx + (ny + 0.08) ** 2) * 3.2))
            bg_r = min(255.0, bg_r + glow * 45)
            bg_g = min(255.0, bg_g + glow * 75)
            bg_b = min(255.0, bg_b + glow * 55)

            # Inner subtle rim highlight
            rim = _smoothstep(-0.04, -0.005, d_box) * (1.0 - _smoothstep(-0.005, 0.008, d_box))
            bg_r = min(255.0, bg_r + rim * 55)
            bg_g = min(255.0, bg_g + rim * 75)
            bg_b = min(255.0, bg_b + rim * 95)

            # Cloud silhouette (union of 3 lobes + rounded base)
            c1 = _sd_circle(nx, ny, -0.04, -0.14, 0.28)
            c2 = _sd_circle(nx, ny, -0.28, 0.01, 0.20)
            c3 = _sd_circle(nx, ny, 0.24, 0.00, 0.22)
            c4 = _sd_rounded_box(nx - 0.01, ny - 0.08, 0.43, 0.14, 0.12)
            d_cloud = min(c1, c2, c3, c4)
            cloud_cov = 1.0 - _smoothstep(-0.012, 0.012, d_cloud)

            # White cloud with soft bottom shading
            cloud_shade = _clamp((ny + 0.35) / 0.65)
            cl_r = 252 - cloud_shade * 18
            cl_g = 254 - cloud_shade * 10
            cl_b = 255

            r = bg_r * (1.0 - cloud_cov) + cl_r * cloud_cov
            g = bg_g * (1.0 - cloud_cov) + cl_g * cloud_cov
            b = bg_b * (1.0 - cloud_cov) + cl_b * cloud_cov

            # Emerald/Teal Vault Backup Down-Arrow Badge at bottom-right / bottom-center
            badge_d = _sd_circle(nx, ny, 0.0, 0.34, 0.23)
            badge_cov = 1.0 - _smoothstep(-0.012, 0.012, badge_d)
            if badge_cov > 0.001:
                bt = _clamp((ny - 0.11) / 0.46)
                bd_r = 16 + bt * 10
                bd_g = 198 - bt * 38
                bd_b = 148 - bt * 20

                # Crisp white arrow inside badge
                shaft = _sd_rounded_box(nx, ny - 0.31, 0.042, 0.10, 0.02)
                # Triangle arrowhead pointing down (apex at y=0.45, base at y=0.34)
                ay = ny - 0.34
                half_w = max(0.0, (0.11 - ay) * 0.95)
                head_d = max(abs(nx) - half_w, ay - 0.11, -ay) if 0.0 <= ay <= 0.11 else 0.1
                arrow_cov = 1.0 - _smoothstep(-0.01, 0.01, min(shaft, head_d))

                ar_r = bd_r * (1.0 - arrow_cov) + 255.0 * arrow_cov
                ar_g = bd_g * (1.0 - arrow_cov) + 255.0 * arrow_cov
                ar_b = bd_b * (1.0 - arrow_cov) + 255.0 * arrow_cov

                r = r * (1.0 - badge_cov) + ar_r * badge_cov
                g = g * (1.0 - badge_cov) + ar_g * badge_cov
                b = b * (1.0 - badge_cov) + ar_b * badge_cov

            idx = (y * size + x) * 4
            buf[idx] = int(_clamp(r / 255.0) * 255)
            buf[idx + 1] = int(_clamp(g / 255.0) * 255)
            buf[idx + 2] = int(_clamp(b / 255.0) * 255)
            buf[idx + 3] = int(_clamp(alpha_box) * 255)

    _write_png_rgba(out_png, size, size, bytes(buf))


def build_icns(output_icns: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        master_png = tmp_path / "icon_512.png"
        render_icon_png(master_png, size=512)
        output_icns.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["/usr/bin/sips", "-s", "format", "icns", str(master_png), "--out", str(output_icns)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )


if __name__ == "__main__":
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("AppIcon.icns")
    build_icns(dest)
    print(f"Generated {dest}")
