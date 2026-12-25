#!/usr/bin/env python3
"""
GOES satellite clouds for the lower 48: where cloud is, in five height bands, from NOAA's GOES-East and GOES-West.

Reads the ABI Cloud Cover Layers product (ABI-L2-CCLC, CONUS sector, every 5 minutes, about 400 KB) and the cloud-top
height product (ABI-L2-ACHAC), both from NOAA Open Data on AWS, no key needed. Each satellite sees the whole country,
so NOAA never learns where anyone is looking.

  decode_ccl(bytes)  -> CCL fields on the satellite's fixed grid (cloud fraction 0..1 per band, NaN = no data)
  decode_acha(bytes) -> cloud-top height in km above sea level (NaN = clear or no data)
  Grid               -> the latitude/longitude grid everything is put on (the same as /v2/storms/us)
  reproject(...)     -> a fixed-grid field sampled on a Grid, with the parallax for clouds at a given height removed
  merge(...)         -> GOES-East and GOES-West on one Grid, each weighted by how straight down it looks

The fixed-grid formulas are from the GOES-R Product User's Guide (PUG), volume 5, section 4.2.8.
"""
from __future__ import annotations
import io, math, re, urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import numpy as np
import h5py

USER_AGENT = "arkturis-forecaster/1"
SATELLITES = {"east": "noaa-goes19", "west": "noaa-goes18"}      # NOAA Open Data on AWS buckets
MAX_BYTES = 10_000_000
FT = 0.0003048                                                   # km per foot
BANDS_FT = (0, 5000, 10000, 18000, 24000)                        # bottoms of CF1..CF5, ft above sea level
BAND_BOTTOMS_KM = tuple(b * FT for b in BANDS_FT)
BAND_TOP_KM = 11.0                                               # top of CF5 when the cloud-top height doesn't say
BAND_MID_KM = tuple((lo + hi) / 2 for lo, hi in zip(BAND_BOTTOMS_KM, BAND_BOTTOMS_KM[1:] + (BAND_TOP_KM,)))
MAX_ZENITH = 78.0                                                # degrees: further over the horizon than this isn't used
ATTRIBUTION = "NOAA GOES-East and GOES-West ABI Cloud Cover Layers"


def _get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=30) as r:
        return r.read(MAX_BYTES)


def latest(bucket, product="ABI-L2-CCLC", now=None, load=_get):
    """Key of the newest file of a product in a bucket, looking back up to two hours."""
    now = datetime.now(timezone.utc) if now is None else now
    for back in (0, 1, 2):
        t = now - timedelta(hours=back)
        found = re.findall(r"<Key>([^<]+\.nc)</Key>", load(f"https://{bucket}.s3.amazonaws.com/?list-type=2&prefix={product}/{t:%Y/%j/%H}/").decode())
        if found:
            return max(found, key=lambda k: re.search(r"_s(\d+)_", k)[1])
    raise ValueError(f"no recent {product} in {bucket}")


def at(bucket, product, when, load=_get, slack_s=90):
    """Key of the last file of a product that started no later than `when` (plus slack_s), for building past pictures."""
    for back in (0, 1):
        t = when - timedelta(hours=back)
        found = re.findall(r"<Key>([^<]+\.nc)</Key>", load(f"https://{bucket}.s3.amazonaws.com/?list-type=2&prefix={product}/{t:%Y/%j/%H}/").decode())
        ok = [k for k in found if scan_time(k) <= when + timedelta(seconds=slack_s)]
        if ok:
            return max(ok, key=scan_time)
    raise ValueError(f"no {product} in {bucket} before {when:%H:%M}")


def times(bucket, product, start, end, load=_get):
    """Start times of a product's files between two times, oldest first."""
    out, t = set(), start.replace(minute=0, second=0, microsecond=0)
    while t <= end:
        for k in re.findall(r"<Key>([^<]+\.nc)</Key>", load(f"https://{bucket}.s3.amazonaws.com/?list-type=2&prefix={product}/{t:%Y/%j/%H}/").decode()):
            s = scan_time(k)
            if start <= s <= end:
                out.add(s)
        t += timedelta(hours=1)
    return sorted(out)


def scan_time(key):
    """Scan start time from a GOES file name (..._sYYYYJJJHHMMSSt_...)."""
    s = re.search(r"_s(\d{13})\d?_", key)[1]
    return datetime.strptime(s, "%Y%j%H%M%S").replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------ fixed grid

@dataclass(frozen=True)
class Projection:
    lon0: float                       # degrees, longitude_of_projection_origin
    h: float = 35786023.0             # m, perspective_point_height
    a: float = 6378137.0              # m, semi_major_axis
    b: float = 6356752.31414          # m, semi_minor_axis

    @property
    def H(self):
        return self.h + self.a


def to_scan(lat, lon, proj: Projection, height_km=0.0):
    """Geodetic latitude, longitude (degrees) and height above the ellipsoid -> GOES scan angles x, y (radians), and the
    local zenith angle (degrees) of the satellite from that point. Arrays broadcast. With height 0 this is the PUG's
    forward formula; a height gives where a cloud at that height appears, which is how parallax is removed."""
    lat, dlon = np.radians(lat), np.radians(np.asarray(lon, float) - proj.lon0)
    e2 = 1 - (proj.b / proj.a) ** 2
    hm = np.asarray(height_km, float) * 1000.0
    n = proj.a / np.sqrt(1 - e2 * np.sin(lat) ** 2)
    X = (n + hm) * np.cos(lat) * np.cos(dlon)
    Y = (n + hm) * np.cos(lat) * np.sin(dlon)
    Z = (n * (1 - e2) + hm) * np.sin(lat)
    sx, sy, sz = proj.H - X, -Y, Z
    r = np.sqrt(sx * sx + sy * sy + sz * sz)
    x, y = np.arcsin(-sy / r), np.arctan(sz / sx)
    # local zenith angle: between the ellipsoid's normal and the line to the satellite (point -> satellite is sx, sy, -sz)
    cos_z = (np.cos(lat) * np.cos(dlon) * sx - np.cos(lat) * np.sin(dlon) * Y - np.sin(lat) * sz) / r
    return x, y, np.degrees(np.arccos(np.clip(cos_z, -1, 1)))


def from_scan(x, y, proj: Projection):
    """GOES scan angles (radians) -> geodetic latitude, longitude (degrees); NaN off the Earth. The PUG's inverse formula."""
    x, y = np.asarray(x, float), np.asarray(y, float)
    a, b, H = proj.a, proj.b, proj.H
    qa = np.sin(x) ** 2 + np.cos(x) ** 2 * (np.cos(y) ** 2 + (a * a) / (b * b) * np.sin(y) ** 2)
    qb = -2 * H * np.cos(x) * np.cos(y)
    qc = H * H - a * a
    disc = qb * qb - 4 * qa * qc
    with np.errstate(invalid="ignore"):
        rs = (-qb - np.sqrt(disc)) / (2 * qa)
    sx, sy, sz = rs * np.cos(x) * np.cos(y), -rs * np.sin(x), rs * np.cos(x) * np.sin(y)
    lat = np.degrees(np.arctan((a * a) / (b * b) * sz / np.sqrt((H - sx) ** 2 + sy * sy)))
    lon = proj.lon0 - np.degrees(np.arctan(sy / (H - sx)))
    bad = disc < 0
    return np.where(bad, np.nan, lat), np.where(bad, np.nan, lon)


# ------------------------------------------------------------------ decoding

@dataclass
class Fixed:
    """Fields on a satellite's fixed grid. x0, dx, y0, dy: scan angle of the first cell's centre and the step (radians)."""
    proj: Projection
    x0: float
    dx: float
    y0: float
    dy: float
    time: datetime
    fields: dict                      # name -> 2D float32 array, rows = y


def _axis(v):
    raw = v[()].astype(np.float64)
    vals = raw * float(v.attrs.get("scale_factor", [1])[0]) + float(v.attrs.get("add_offset", [0])[0])
    if len(vals) < 2:
        raise ValueError("axis too short")
    step = (vals[-1] - vals[0]) / (len(vals) - 1)
    if not np.allclose(np.diff(vals), step, atol=abs(step) * 1e-3):
        raise ValueError("uneven axis")
    return float(vals[0]), float(step)


def _open(data):
    f = h5py.File(io.BytesIO(data), "r")
    p = f["goes_imager_projection"].attrs
    g = lambda k, d: float(np.asarray(p.get(k, [d])).ravel()[0])
    sweep = p.get("sweep_angle_axis", b"x")
    if (sweep.decode() if isinstance(sweep, bytes) else str(sweep)) != "x":
        raise ValueError("only sweep-x (GOES-R) is supported")
    proj = Projection(g("longitude_of_projection_origin", -75), g("perspective_point_height", 35786023.0), g("semi_major_axis", 6378137.0), g("semi_minor_axis", 6356752.31414))
    t = f.attrs.get("time_coverage_start", b"")
    t = t.decode() if isinstance(t, bytes) else str(t)
    time = datetime.fromisoformat(t.replace("Z", "+00:00")) if t else datetime.now(timezone.utc)
    x0, dx = _axis(f["x"])
    y0, dy = _axis(f["y"])
    return f, proj, x0, dx, y0, dy, time


def decode_ccl(data):
    """An ABI-L2-CCL file -> Fixed with fields cf1..cf5: cloud fraction 0..1 in each band, NaN where there's no data
    (128 = off the Earth's disk, 255 = fill). Clear pixels (quality flag 2 in the product) are real data: no cloud."""
    f, proj, x0, dx, y0, dy, time = _open(data)
    with f:
        fields = {}
        for i in range(1, 6):
            raw = f[f"CF{i}"][()]
            fields[f"cf{i}"] = np.where(raw <= 100, raw.astype(np.float32) / 100, np.float32(np.nan))
    return Fixed(proj, x0, dx, y0, dy, time, fields)


def decode_acha(data):
    """An ABI-L2-ACHA file -> Fixed with field 'top': cloud-top height in km above sea level (NaN where clear)."""
    f, proj, x0, dx, y0, dy, time = _open(data)
    with f:
        v = f["HT"]
        raw = v[()]
        fill = int(np.asarray(v.attrs.get("_FillValue", [65535])).ravel()[0])
        km = raw.astype(np.float32) * float(v.attrs.get("scale_factor", [1])[0]) / 1000 + float(v.attrs.get("add_offset", [0])[0]) / 1000
        top = np.where(raw == fill, np.float32(np.nan), km)
    return Fixed(proj, x0, dx, y0, dy, time, {"top": top})


# ------------------------------------------------------------------ the target grid

@dataclass(frozen=True)
class Grid:
    """Cell centres: north - j * step, west + i * step. The default is the /v2/storms/us grid (MRMS, 0.1 degree)."""
    north: float = 54.95
    west: float = -129.95
    step: float = 0.1
    ny: int = 350
    nx: int = 700

    def lats(self):
        return self.north - np.arange(self.ny) * self.step

    def lons(self):
        return self.west + np.arange(self.nx) * self.step


_CACHE = {}


def sample_index(fixed: Fixed, grid: Grid, height_km):
    """(row index, column index, zenith angle) of the fixed-grid cell that sees each grid cell's air at height_km.
    Index -1 = not seen. Cached: the grids don't move."""
    shape = next(iter(fixed.fields.values())).shape
    key = (fixed.proj, round(fixed.x0, 7), round(fixed.dx, 9), round(fixed.y0, 7), round(fixed.dy, 9), shape, grid, round(height_km, 3))
    hit = _CACHE.get(key)
    if hit is None:
        lat, lon = np.meshgrid(grid.lats(), grid.lons(), indexing="ij")
        x, y, zen = to_scan(lat, lon, fixed.proj, height_km)
        i = np.rint((x - fixed.x0) / fixed.dx).astype(np.int32)
        j = np.rint((y - fixed.y0) / fixed.dy).astype(np.int32)
        ok = (i >= 0) & (i < shape[1]) & (j >= 0) & (j < shape[0]) & (zen < MAX_ZENITH)
        hit = (np.where(ok, j, -1), np.where(ok, i, -1), zen.astype(np.float32))
        if len(_CACHE) > 64:
            _CACHE.clear()
        _CACHE[key] = hit
    return hit


def reproject(fixed: Fixed, name, grid: Grid, height_km=0.0):
    """A fixed-grid field on the grid (nearest cell), seen at height_km so a cloud there lands over the ground under it."""
    j, i, _ = sample_index(fixed, grid, height_km)
    a = fixed.fields[name]
    return np.where(j >= 0, a[np.maximum(j, 0), np.maximum(i, 0)], np.float32(np.nan))


def weight(fixed: Fixed, grid: Grid, height_km=0.0):
    """How much to trust a satellite at each cell: cos(zenith)^2, 0 where it doesn't see."""
    j, _, zen = sample_index(fixed, grid, height_km)
    return np.where(j >= 0, np.cos(np.radians(zen)) ** 2, 0).astype(np.float32)


def merge(views, name, grid: Grid, height_km=0.0):
    """One field from several satellites: a weighted mean of those with data, so seams fade instead of jumping."""
    num = np.zeros((grid.ny, grid.nx), np.float32)
    den = np.zeros((grid.ny, grid.nx), np.float32)
    for f in views:
        if f is None or name not in f.fields:
            continue
        v = reproject(f, name, grid, height_km)
        w = np.where(np.isnan(v), 0, weight(f, grid, height_km))
        num += w * np.nan_to_num(v)
        den += w
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(den > 0, num / den, np.float32(np.nan)).astype(np.float32)


def bands(ccl_views, grid: Grid):
    """(5, ny, nx) cloud fraction per band, each band sampled at its middle height so the parallax is gone."""
    return np.stack([merge(ccl_views, f"cf{k + 1}", grid, BAND_MID_KM[k]) for k in range(5)])


def tops(acha_views, grid: Grid, height_km=6.0):
    """(ny, nx) cloud-top height in km (NaN = none known); parallax removed for a typical cloud-top height."""
    return merge(acha_views, "top", grid, height_km)


if __name__ == "__main__":
    import sys, time as _t
    g = Grid()
    t = _t.time()
    ccl = [decode_ccl(_get(f"https://{b}.s3.amazonaws.com/{latest(b)}")) for b in SATELLITES.values()]
    cf = bands(ccl, g)
    print(f"Merged {len(ccl)} satellites in {_t.time() - t:.1f} s; covered {np.isfinite(cf[0]).mean():.0%} of the grid;",
          "mean fraction per band", [round(float(np.nanmean(c)), 2) for c in cf], file=sys.stderr)
