#!/usr/bin/env python3
"""
How the clouds and storms are moving, for MSCLO's loop and short forecast (cloud3d.py).

Each picture is boiled down to three flat fields on its 0.1-degree grid, one per height range (low, middle, high):
how much weather there is in that range, from the cloud fraction and the radar. Two pictures some minutes apart
are compared tile by tile: each 2-degree tile of the newer field is matched against the older one shifted up to
MAX_SHIFT cells in every direction, and the best match (to a fraction of a cell) is how far that tile moved. Tiles
with nothing to follow (clear sky, or a featureless deck) take the motion of their neighbours.

The answer is a displacement rate on a coarse grid (one value per degree), in grid cells per hour: dx towards the
east (columns), dy towards the south (rows). Viewers move a picture by sampling it at p - rate * time.
"""
from __future__ import annotations
import numpy as np

LAYERS_KM = ((0.0, 3.0), (3.0, 7.0), (7.0, 99.0))    # low, middle, high
LAYER_MID_KM = (1.5, 5.0, 9.0)
TILE = 10                    # cells (0.1 degree) between tile centres: one value per degree
HALF = 10                    # a tile reaches this many cells either side of its centre: 2 degrees across
MAX_SHIFT = 8                # cells: 0.8 degree, about 280 km/h over 15 minutes
MIN_SIGNAL = 0.03            # a tile needs this much weather on average to be followed
MIN_CONTRAST = 0.15          # and its best match must stand out this much from the average match
SMOOTH_TILES = 2.0           # how far missing tiles borrow from their neighbours (Gaussian sigma, in tiles)
KEEP = 0.4                   # share of the previous estimate kept, so the field doesn't flicker


def fields(cloud, dbz, z0, dz, no_data=255):
    """(3, ny, nx) uint8 weather amounts (0-255) per height range from a picture's two planes, each (nz, ny, nx)."""
    nz = cloud.shape[0]
    z = z0 + dz * np.arange(nz)
    c = np.where(cloud > 100, 0, cloud).astype(np.float32) / 100            # no satellite data counts as clear
    out = np.zeros((len(LAYERS_KM),) + cloud.shape[1:], np.uint8)
    for n, (lo, hi) in enumerate(LAYERS_KM):
        k = (z >= lo) & (z < hi)
        if not k.any():
            continue
        amount = c[k].mean(axis=0)
        rain = np.clip((dbz[k].max(axis=0).astype(np.float32) - 10) / 40, 0, 1)
        out[n] = np.rint(np.maximum(amount, rain) * 255)
    return out


def _box_sums(a, rows, cols):
    """Sum of a over the (2 * HALF)-cell square around each (row, col) tile centre, from an integral image."""
    s = np.zeros((a.shape[0] + 1, a.shape[1] + 1), np.float64)
    s[1:, 1:] = a.cumsum(0).cumsum(1)
    r0, r1 = np.clip(rows - HALF, 0, a.shape[0]), np.clip(rows + HALF, 0, a.shape[0])
    c0, c1 = np.clip(cols - HALF, 0, a.shape[1]), np.clip(cols + HALF, 0, a.shape[1])
    return s[r1][:, c1] - s[r0][:, c1] - s[r1][:, c0] + s[r0][:, c0]


def centres(ny, nx):
    """Tile centre rows and columns on the 0.1-degree grid (the middle of each TILE x TILE block)."""
    return np.arange(TILE // 2, ny, TILE), np.arange(TILE // 2, nx, TILE)


def _shift(a, dy, dx):
    """a moved dy rows down and dx columns right; what comes in from the edge is zero."""
    out = np.zeros_like(a)
    ys, yd = (slice(0, a.shape[0] - dy), slice(dy, None)) if dy >= 0 else (slice(-dy, None), slice(0, a.shape[0] + dy))
    xs, xd = (slice(0, a.shape[1] - dx), slice(dx, None)) if dx >= 0 else (slice(-dx, None), slice(0, a.shape[1] + dx))
    out[yd, xd] = a[ys, xs]
    return out


def _parabola(m, p, n):
    """Offset of the minimum of a parabola through (-1, m), (0, p), (1, n), within half a cell."""
    d = m - 2 * p + n
    return np.where(d > 1e-9, np.clip((m - n) / (2 * np.where(d > 1e-9, d, 1)), -0.5, 0.5), 0.0)


def estimate(older, newer):
    """How far each tile moved from `older` to `newer` (2D float fields, same shape): (dy, dx, ok), each on the tile grid,
    in cells. ok is False where there was nothing to follow."""
    a, b = older.astype(np.float32), newer.astype(np.float32)
    rows, cols = centres(*a.shape)
    shifts = range(-MAX_SHIFT, MAX_SHIFT + 1)
    n = len(shifts)
    cost = np.empty((n, n, len(rows), len(cols)), np.float64)
    for i, dy in enumerate(shifts):
        for j, dx in enumerate(shifts):
            d = b - _shift(a, dy, dx)
            cost[i, j] = _box_sums(d * d, rows, cols)
    flat = cost.reshape(n * n, len(rows), len(cols))
    best = flat.argmin(axis=0)
    bi, bj = np.divmod(best, n)
    r, c = np.indices(best.shape)
    lo = flat[best, r, c]
    signal = _box_sums(b, rows, cols) / (2 * HALF) ** 2
    mean = flat.mean(axis=0)
    ok = (signal >= MIN_SIGNAL) & ((mean - lo) > MIN_CONTRAST * mean) & (bi > 0) & (bi < n - 1) & (bj > 0) & (bj < n - 1)
    ci, cj = np.clip(bi, 1, n - 2), np.clip(bj, 1, n - 2)
    fy = _parabola(cost[ci - 1, cj, r, c], cost[ci, cj, r, c], cost[ci + 1, cj, r, c])
    fx = _parabola(cost[ci, cj - 1, r, c], cost[ci, cj, r, c], cost[ci, cj + 1, r, c])
    return (bi - MAX_SHIFT + fy), (bj - MAX_SHIFT + fx), ok


def _gauss(a, sigma):
    k = np.exp(-0.5 * (np.arange(-3 * int(np.ceil(sigma)), 3 * int(np.ceil(sigma)) + 1) / sigma) ** 2)
    k /= k.sum()
    h = len(k) // 2
    same = lambda v: np.convolve(v, k, mode="full")[h:h + len(v)]      # "same" for any length, even shorter than k
    a = np.apply_along_axis(same, 0, a)
    return np.apply_along_axis(same, 1, a)


def fill(v, ok):
    """Values where ok, and a smooth blend of the nearby ones elsewhere (the median of all of them if none are near)."""
    if not ok.any():
        return np.zeros_like(v, np.float64)
    w = _gauss(ok.astype(np.float64), SMOOTH_TILES)
    s = _gauss(np.where(ok, v, 0.0), SMOOTH_TILES)
    near = w > 1e-3
    out = np.where(near, s / np.where(near, w, 1), np.median(v[ok]))
    return np.where(ok, v, out)


def _pair(x, n):
    """The one or two whole steps around x (of n), and how much each counts."""
    a = min(int(x), n - 1)
    f = x - a
    return ((a, 1 - f), (a + 1, f)) if f > 0 and a + 1 < n else ((a, 1.0),)


class Motion:
    """The latest motion estimate, per height range, kept smooth from one picture to the next."""

    def __init__(self):
        self.dy = self.dx = None          # (layers, tile rows, tile cols), cells per hour
        self.time = None

    def update(self, older, newer, minutes, time=None):
        """older and newer: (layers, ny, nx) fields from fields(), `minutes` apart."""
        if minutes <= 0:
            return
        dys, dxs = [], []
        for n in range(older.shape[0]):
            dy, dx, ok = estimate(older[n], newer[n])
            dys.append(fill(dy, ok) * 60 / minutes)
            dxs.append(fill(dx, ok) * 60 / minutes)
        dy, dx = np.stack(dys), np.stack(dxs)
        if self.dy is not None and self.dy.shape == dy.shape:
            dy, dx = KEEP * self.dy + (1 - KEEP) * dy, KEEP * self.dx + (1 - KEEP) * dx
        self.dy, self.dx, self.time = dy, dx, time

    def rate_at(self, grid, lat, lon, km):
        """How fast the weather at a point and height (km above sea level) is moving: (dy southward, dx eastward) in cells
        an hour, read between the tile centres and between the height ranges' middles. None until there's an estimate."""
        dy, dx = self.dy, self.dx
        if dy is None or dx is None or dy.shape != dx.shape:
            return None
        rows, cols = centres(grid.ny, grid.nx)
        k = float(np.interp(km, LAYER_MID_KM, range(len(LAYER_MID_KM))))
        j = float(np.clip(((grid.north - lat) / grid.step - rows[0]) / TILE, 0, len(rows) - 1))
        i = float(np.clip(((lon - grid.west) / grid.step - cols[0]) / TILE, 0, len(cols) - 1))
        out = [0.0, 0.0]
        for a, wa in _pair(k, len(LAYERS_KM)):
            for b, wb in _pair(j, len(rows)):
                for c, wc in _pair(i, len(cols)):
                    out[0] += wa * wb * wc * float(dy[a, b, c])
                    out[1] += wa * wb * wc * float(dx[a, b, c])
        return out[0], out[1]

    def doc(self, grid, scale=0.5):
        """For the frames answer: the tile grid, and the rates as base64 int8 in units of `scale` cells per hour."""
        import base64
        if self.dy is None:
            return None
        rows, cols = centres(grid.ny, grid.nx)
        q = lambda a: base64.b64encode(np.clip(np.rint(a / scale), -127, 127).astype(np.int8).tobytes()).decode()
        return {"nx": len(cols), "ny": len(rows), "north": round(grid.north - rows[0] * grid.step, 4),
                "west": round(grid.west + cols[0] * grid.step, 4), "step": round(TILE * grid.step, 4),
                "heights_km": list(LAYER_MID_KM), "scale": scale, "dx": q(self.dx), "dy": q(self.dy)}
