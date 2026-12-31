#!/usr/bin/env python3
"""
Builds data/elevation-0p1.bin.gz: the average ground elevation of each 0.1 degree cell of the area covered (area.py), for the
temperature-at-elevation and feels-like maps (maps.py). Run once; the file is checked in.

Source: the Terrarium elevation tiles on AWS (Mapzen/Linux Foundation "Terrain Tiles", from USGS 3DEP/SRTM and
others; public), at zoom 6 (about 2.4 km pixels). Water is counted as sea level.

File: int16 little-endian metres, row by row from the north-west corner, on the grid NORTH, WEST, STEP of maps.py.
"""
import gzip, io, math, os, sys, urllib.request

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from maps import FINE

Z = 6
URL = "https://elevation-tiles-prod.s3.amazonaws.com/terrarium/{z}/{x}/{y}.png"
OUT = os.path.join(os.path.dirname(__file__), "..", "data", "elevation-0p1.bin.gz")


def tile_xy(lat, lon):
    n = 2 ** Z
    return (lon + 180) / 360 * n, (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n


def main():
    g = FINE
    x0, y0 = (int(v) for v in tile_xy(g.north + g.step, g.west - g.step))
    x1, y1 = (int(v) for v in tile_xy(g.south - g.step, g.east + g.step))
    total, count = np.zeros(g.ny * g.nx), np.zeros(g.ny * g.nx)
    for ty in range(y0, y1 + 1):
        for tx in range(x0, x1 + 1):
            with urllib.request.urlopen(URL.format(z=Z, x=tx, y=ty), timeout=60) as r:
                a = np.asarray(Image.open(io.BytesIO(r.read())).convert("RGB")).astype(np.float64)
            e = np.maximum(a[..., 0] * 256 + a[..., 1] + a[..., 2] / 256 - 32768, 0)
            py, px = np.mgrid[0:256, 0:256] + 0.5
            lon = (tx + px / 256) / 2 ** Z * 360 - 180
            lat = np.degrees(np.arctan(np.sinh(math.pi * (1 - 2 * (ty + py / 256) / 2 ** Z))))
            j, i = np.rint((g.north - lat) / g.step).astype(int), np.rint((lon - g.west) / g.step).astype(int)
            ok = (j >= 0) & (j < g.ny) & (i >= 0) & (i < g.nx)
            k = j[ok] * g.nx + i[ok]
            total += np.bincount(k, e[ok], g.ny * g.nx); count += np.bincount(k, minlength=g.ny * g.nx)
            print(f"tile {tx},{ty}", file=sys.stderr)
    elev = np.where(count > 0, total / np.maximum(count, 1), 0).reshape(g.ny, g.nx)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with gzip.open(OUT, "wb", 9) as f:
        f.write(np.rint(elev).astype("<i2").tobytes())
    print(f"{OUT}: {g.ny}x{g.nx}, highest {elev.max():.0f} m", file=sys.stderr)


if __name__ == "__main__":
    main()
