"""Generate a sleek Apple-system-vibe macOS .icns icon for iCloud Downloader."""

from __future__ import annotations

import math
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


def _sd_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float, r: float) -> float:
    pax, pay = px - ax, py - ay
    bax, bay = bx - ax, by - ay
    denom = bax * bax + bay * bay
    h = _clamp((pax * bax + pay * bay) / denom) if denom > 0 else 0.0
    return math.hypot(pax - bax * h, pay - bay * h) - r


def _sd_cloud(nx: float, ny: float) -> float:
    c1 = _sd_circle(nx, ny, -0.05, -0.14, 0.27)
    c2 = _sd_circle(nx, ny, -0.29, 0.03, 0.19)
    c3 = _sd_circle(nx, ny, 0.25, 0.02, 0.21)
    c4 = _sd_rounded_box(nx - 0.01, ny - 0.10, 0.43, 0.13, 0.12)
    return min(c1, c2, c3, c4)


def _sd_download_glyph(nx: float, ny: float) -> float:
    # Crisp SF-Symbols-inspired rounded arrow shaft + chevron + base tray
    shaft = _sd_segment(nx, ny, 0.0, -0.02, 0.0, 0.34, 0.042)
    left_arm = _sd_segment(nx, ny, -0.15, 0.20, 0.0, 0.36, 0.040)
    right_arm = _sd_segment(nx, ny, 0.15, 0.20, 0.0, 0.36, 0.040)
    tray_base = _sd_segment(nx, ny, -0.22, 0.49, 0.22, 0.49, 0.034)
    return min(shaft, left_arm, right_arm, tray_base)


def render_icon_png(out_png: Path, size: int = 512) -> None:
    buf = bytearray(size * size * 4)
    inv = 2.0 / size

    for y in range(size):
        ny = y * inv - 1.0
        for x in range(size):
            nx = x * inv - 1.0

            # Outer macOS continuous-style squircle silhouette
            d_box = _sd_rounded_box(nx, ny, 0.86, 0.86, 0.24)
            alpha_box = 1.0 - _smoothstep(-0.008, 0.008, d_box)
            if alpha_box <= 0.001:
                continue

            # Apple system Azure -> SF Blue -> Deep Sapphire vertical + diagonal sheen gradient
            vt = _clamp((ny + 0.86) / 1.72)
            bg_r = 76.0 * (1.0 - vt) + 4.0 * vt
            bg_g = 186.0 * (1.0 - vt) + 84.0 * vt
            bg_b = 255.0 * (1.0 - vt) + 228.0 * vt

            # Soft top-center ambient sky highlight
            top_glow = math.exp(-((nx * nx) * 2.2 + ((ny + 0.55) ** 2) * 3.0))
            bg_r = min(255.0, bg_r + top_glow * 42.0)
            bg_g = min(255.0, bg_g + top_glow * 36.0)
            bg_b = min(255.0, bg_b + top_glow * 12.0)

            # Subtle inner specular rim highlight
            rim = _smoothstep(-0.032, -0.006, d_box) * (1.0 - _smoothstep(-0.006, 0.006, d_box))
            top_weight = _clamp(1.1 - (ny + 0.86) * 0.55)
            rim *= 0.45 + 0.55 * top_weight
            bg_r = min(255.0, bg_r + rim * 70.0)
            bg_g = min(255.0, bg_g + rim * 70.0)
            bg_b = min(255.0, bg_b + rim * 70.0)

            # Soft cloud drop shadow
            d_shadow = _sd_cloud(nx, ny - 0.045)
            shadow_cov = (1.0 - _smoothstep(-0.06, 0.08, d_shadow)) * 0.22
            r = bg_r * (1.0 - shadow_cov) + 4.0 * shadow_cov
            g = bg_g * (1.0 - shadow_cov) + 24.0 * shadow_cov
            b = bg_b * (1.0 - shadow_cov) + 78.0 * shadow_cov

            # Translucent Apple white cloud
            d_cloud = _sd_cloud(nx, ny)
            cloud_cov = 1.0 - _smoothstep(-0.010, 0.010, d_cloud)
            cloud_grad = _clamp((ny + 0.36) / 0.62)
            cl_r = 255.0 - cloud_grad * 14.0
            cl_g = 255.0 - cloud_grad * 8.0
            cl_b = 255.0

            r = r * (1.0 - cloud_cov) + cl_r * cloud_cov
            g = g * (1.0 - cloud_cov) + cl_g * cloud_cov
            b = b * (1.0 - cloud_cov) + cl_b * cloud_cov

            # Subtle frosted pill cradling the downward glyph
            d_pill = _sd_circle(nx, ny, 0.0, 0.24, 0.29)
            pill_cov = (1.0 - _smoothstep(-0.014, 0.014, d_pill)) * 0.18
            # Clean crisp white downward arrow + tray glyph
            d_glyph_shadow = _sd_download_glyph(nx, ny - 0.025)
            g_shad_cov = (1.0 - _smoothstep(-0.03, 0.05, d_glyph_shadow)) * 0.22
            r = r * (1.0 - g_shad_cov) + 4.0 * g_shad_cov
            g = g * (1.0 - g_shad_cov) + 28.0 * g_shad_cov
            b = b * (1.0 - g_shad_cov) + 90.0 * g_shad_cov

            d_glyph = _sd_download_glyph(nx, ny)
            glyph_cov = 1.0 - _smoothstep(-0.008, 0.008, d_glyph)
            # Over white cloud, tint download stem royal Apple blue; below cloud, bright white!
            stem_is_on_cloud = cloud_cov
            gl_r = 255.0 * (1.0 - stem_is_on_cloud) + 8.0 * stem_is_on_cloud
            gl_g = 255.0 * (1.0 - stem_is_on_cloud) + 104.0 * stem_is_on_cloud
            gl_b = 255.0 * (1.0 - stem_is_on_cloud) + 236.0 * stem_is_on_cloud

            r = r * (1.0 - glyph_cov) + gl_r * glyph_cov
            g = g * (1.0 - glyph_cov) + gl_g * glyph_cov
            b = b * (1.0 - glyph_cov) + gl_b * glyph_cov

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
