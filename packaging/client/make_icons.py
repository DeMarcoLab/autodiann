#!/usr/bin/env python3
"""Draw the autodiann app icon (standard library only) and write it as
PNG (Linux), ICO (Windows) and, on macOS, ICNS (via iconutil).

    python3 packaging/client/make_icons.py [OUT_DIR]

The design: three chromatogram peaks over a baseline, white on a blue
rounded square.
"""

import math
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

TOP = (0x2f, 0x6f, 0xde)
BOTTOM = (0x1b, 0x3f, 0x8f)
PEAKS = ((0.33, 0.40, 0.045), (0.52, 0.56, 0.038), (0.69, 0.28, 0.055))  # x, height, sigma
BASE_Y, X0, X1 = 0.73, 0.17, 0.83


def _clamp(v):
    return 0.0 if v < 0 else 1.0 if v > 1 else v


def render(n):
    """RGBA rows (bytes) of the icon at n x n."""
    margin, radius = 0.06 * n, 0.2 * n
    rows = []
    for j in range(n):
        y = (j + 0.5) / n
        t = y
        bg = tuple(TOP[k] + (BOTTOM[k] - TOP[k]) * t for k in range(3))
        row = bytearray()
        for i in range(n):
            px, py = i + 0.5, j + 0.5
            # Rounded square: distance to its edge, antialiased over a pixel.
            dx = max(margin + radius - px, 0, px - (n - margin - radius))
            dy = max(margin + radius - py, 0, py - (n - margin - radius))
            a_bg = _clamp(radius - math.hypot(dx, dy) + 0.5)
            if a_bg == 0:
                row += b"\0\0\0\0"
                continue
            x = (i + 0.5) / n
            curve = BASE_Y - sum(h * math.exp(-((x - c) / s) ** 2 / 2) for c, h, s in PEAKS)
            fill = (_clamp((y - curve) * n + 0.5) * _clamp((BASE_Y - y) * n + 0.5)
                    * _clamp((x - X0) * n + 0.5) * _clamp((X1 - x) * n + 0.5))
            # The baseline, a little wider than the peaks.
            line = (_clamp(0.018 * n - abs(y - BASE_Y - 0.009) * n + 0.5)
                    * _clamp((x - 0.13) * n + 0.5) * _clamp((0.87 - x) * n + 0.5))
            w = max(fill * 0.95, line)
            r, g, b = (bg[k] * (1 - w) + 255 * w for k in range(3))
            row += bytes((int(r), int(g), int(b), int(255 * a_bg)))
        rows.append(bytes(row))
    return rows


def downscale(rows, n, m):
    """Box-filter n x n RGBA rows down to m x m (n a multiple of m)."""
    f = n // m
    out = []
    for j in range(m):
        src = rows[j * f:(j + 1) * f]
        row = bytearray()
        for i in range(m):
            acc = [0, 0, 0, 0]
            for r in src:
                for p in range(i * f * 4, (i + 1) * f * 4, 4):
                    a = r[p + 3]
                    acc[0] += r[p] * a
                    acc[1] += r[p + 1] * a
                    acc[2] += r[p + 2] * a
                    acc[3] += a
            a = acc[3]
            row += (bytes((acc[0] // a, acc[1] // a, acc[2] // a, a // (f * f)))
                    if a else b"\0\0\0\0")
        out.append(bytes(row))
    return out


def png(rows):
    n = len(rows)
    raw = b"".join(b"\0" + r for r in rows)

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def ico(pngs):
    """An ICO holding PNG images: {size: png bytes}."""
    sizes = sorted(pngs)
    head = struct.pack("<HHH", 0, 1, len(sizes))
    offset = 6 + 16 * len(sizes)
    entries, data = b"", b""
    for s in sizes:
        d = pngs[s]
        entries += struct.pack("<BBBBHHII", s % 256, s % 256, 0, 0, 1, 32, len(d), offset + len(data))
        data += d
    return head + entries + data


def main(out=None):
    out = Path(out or Path(__file__).resolve().parent / "icons")
    out.mkdir(parents=True, exist_ok=True)
    big = render(1024)
    images = {1024: big}
    for m in (512, 256, 128, 64, 32, 16):
        images[m] = downscale(big, 1024, m)
    images[48] = downscale(render(96), 96, 48)
    pngs = {s: png(r) for s, r in images.items()}
    (out / "autodiann.png").write_bytes(pngs[256])
    (out / "autodiann-512.png").write_bytes(pngs[512])
    (out / "autodiann.ico").write_bytes(ico({s: pngs[s] for s in (16, 32, 48, 64, 256)}))
    if sys.platform == "darwin" and shutil.which("iconutil"):
        with tempfile.TemporaryDirectory() as tmp:
            iconset = Path(tmp) / "autodiann.iconset"
            iconset.mkdir()
            for s in (16, 32, 128, 256, 512):
                (iconset / f"icon_{s}x{s}.png").write_bytes(pngs[s])
                (iconset / f"icon_{s}x{s}@2x.png").write_bytes(pngs[s * 2])
            subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o",
                            str(out / "autodiann.icns")], check=True)
    return out


if __name__ == "__main__":
    print(main(sys.argv[1] if len(sys.argv) > 1 else None))
