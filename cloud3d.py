#!/usr/bin/env python3
"""
A 3D picture of the clouds and the rain and snow over the lower 48, rebuilt every 5 minutes from three live sources:

  - GOES-East and GOES-West (goes.py): how much of each 0.1-degree cell is cloudy in five height bands (surface to
    5,000 ft, 5,000-10,000, 10,000-18,000, 18,000-24,000 and above 24,000 ft above sea level), and how high the cloud
    tops are. Satellites see cloud from above, day and night, but not the bases.
  - Airport reports (clouds.py): cloud bases and cover near airports. Below the lowest reported base the air is clear;
    a reported layer is there even when a higher deck hides it from the satellites.
  - The MRMS radar mosaic (storms.py): rain and snow inside the cloud and falling out of it.

Like the radar, nothing is downloaded until someone asks, and downloads stop again WATCH_S after the last request.

Answer: a 4-byte little-endian header length, a JSON header, then two planes of one byte per cell, each west to east,
then north to south, then bottom to top: cloud fraction in percent (0-100, 255 = no satellite data), then radar
reflectivity in dBZ (0 = no echo). The header says {nx, ny, nz, north, west, step, z0, dz, time, ...}: north and west
are the first cell's centre in degrees, z0 and dz are km above sea level. A cell reaches dz/2 below and above its
height, except the lowest, which reaches down to sea level.
"""
from __future__ import annotations
import gzip, json, logging, math, struct, threading, time
from collections import OrderedDict
from datetime import datetime, timezone
import numpy as np
import goes

Z0, DZ, NZ = 0.5, 0.5, 28           # km above sea level: 0.5 to 14 km, the same heights as the radar's lower levels
NO_DATA = 255
EVERY_S = 60                        # look for new satellite files this often (they come every 5 minutes)
WATCH_S = 600                       # keep downloading this long after the last request
RETRY_S = 60
MAX_AGE_S = 20 * 60                 # older satellite pictures aren't shown as the sky now
RADAR_MAX_AGE_S = 20 * 60
TOP_MARGIN_KM = 0.5                 # no cloud more than this above the satellite's cloud-top height
COVER = {"FEW": 0.19, "SCT": 0.44, "BKN": 0.75, "OVC": 1.0}   # middle of 1-2, 3-4, 5-7 and 8 eighths
METAR_R_KM = 25.0                   # an airport's report counts fully at the field, half at about 21 km ...
METAR_MAX_KM = 60.0                 # ... and not at all past this
CEILOMETER_FT = 12000               # automated stations see cloud bases up to 12,000 ft above the field
LAYER_KM = 0.5                      # a reported layer is drawn at least this thick
RADII = (30, 60, 100, 150)          # nm, as for storms
CACHE_MAX = 24
ATTRIBUTION = "NOAA GOES-East/West ABI Cloud Cover Layers and Cloud Top Height, NOAA/NWS Aviation Weather Center METARs, NOAA/NWS MRMS"


def heights():
    return Z0 + DZ * np.arange(NZ)


def satellite_profile(cf, top=None):
    """(5, ny, nx) band fractions (0..1, NaN = no data) and cloud-top heights in km (NaN = unknown) -> (NZ, ny, nx)
    fractions. Each band fills its height range evenly. The top band reaches up to the cloud top, or goes up to
    goes.BAND_TOP_KM where the top isn't known. Above a known top there is no cloud."""
    z = heights()
    ny, nx = cf.shape[1:]
    if top is None:
        top = np.full((ny, nx), np.nan, np.float32)
    band = np.searchsorted(np.array(goes.BAND_BOTTOMS_KM), z, side="right") - 1      # band of each layer
    vol = cf[band].copy()                                                         # (NZ, ny, nx)
    ceiling = np.where(np.isfinite(top) & (top > goes.BAND_BOTTOMS_KM[-1]), top, goes.BAND_TOP_KM)
    vol[(z[:, None, None] - DZ / 2) > ceiling[None]] = 0
    over = np.isfinite(top)[None] & ((z[:, None, None] - DZ / 2) > (top + TOP_MARGIN_KM)[None])
    vol[over & np.isfinite(vol)] = 0
    return vol


def apply_metars(vol, reports, grid: goes.Grid):
    """Refines a (NZ, ny, nx) fraction volume near airports, in place. Each cell listens to its nearest report (by
    weight w = exp(-(d / METAR_R_KM)^2)). Below the lowest base, as high as the station can see, cloud is scaled
    by 1 - w; a reported layer is at least w * its cover from its base up LAYER_KM. Returns the number of airports used."""
    ny, nx = grid.ny, grid.nx
    best_w = np.zeros((ny, nx), np.float32)
    best_s = np.full((ny, nx), -1, np.int32)
    lats, lons = grid.lats(), grid.lons()
    dlat = METAR_MAX_KM / 111.2
    used = []
    for s, r in enumerate(reports):
        j0, j1 = np.searchsorted(-lats, [-(r["lat"] + dlat), -(r["lat"] - dlat)])
        dlon = dlat / max(0.2, math.cos(math.radians(r["lat"])))
        i0, i1 = np.searchsorted(lons, [r["lon"] - dlon, r["lon"] + dlon])
        if j0 >= j1 or i0 >= i1:
            continue
        dy = (lats[j0:j1, None] - r["lat"]) * 111.2
        dx = (lons[None, i0:i1] - r["lon"]) * 111.2 * math.cos(math.radians(r["lat"]))
        d2 = dy * dy + dx * dx
        w = np.where(d2 <= METAR_MAX_KM ** 2, np.exp(-d2 / METAR_R_KM ** 2), 0).astype(np.float32)
        win = (slice(j0, j1), slice(i0, i1))
        better = w > best_w[win]
        if better.any():
            best_w[win] = np.where(better, w, best_w[win])
            best_s[win] = np.where(better, s, best_s[win])
            used.append(s)
    z = heights()[:, None]
    n = 0
    for s in set(used):
        cells = best_s == s
        if not cells.any():
            continue
        n += 1
        r = reports[s]
        ground = r["elev_ft"] * goes.FT
        bases = [(ground + ft * goes.FT, COVER.get(c, 1.0)) for c, ft in r["layers"]]
        seen = ground + max([CEILOMETER_FT] + [ft for _, ft in r["layers"]]) * goes.FT
        lowest = min((b for b, _ in bases), default=math.inf)
        w = best_w[cells][None, :]                                               # (1, k)
        col = vol[:, cells]                                                      # (NZ, k)
        known = np.isfinite(col)
        below = (z < lowest) & (z - DZ / 2 <= seen)
        col = np.where(below & known, col * (1 - w), col)
        for b, c in bases:
            inside = (z + DZ / 2 > b) & (z - DZ / 2 < b + LAYER_KM)
            col = np.where(inside & known, np.maximum(col, w * c), col)
        vol[:, cells] = col
    return n


def build(cf, top, reports, grid: goes.Grid, radar=None):
    """(cloud percent uint8 with NO_DATA, dBZ uint8, airports used), each (NZ, ny, nx)."""
    vol = satellite_profile(cf, top)
    n = apply_metars(vol, reports or [], grid)
    cloud = np.where(np.isfinite(vol), np.rint(np.clip(vol, 0, 1) * 100), NO_DATA).astype(np.uint8)
    dbz = radar if radar is not None else np.zeros_like(cloud)
    if dbz.shape != cloud.shape:
        raise ValueError("radar grid doesn't match")
    return cloud, dbz, n


def pack(cloud, dbz, grid: goes.Grid, meta, j0=0, i0=0):
    """The binary answer for a (NZ, ny, nx) pair of planes whose first cell is row j0, column i0 of the grid."""
    head = {"nx": cloud.shape[2], "ny": cloud.shape[1], "nz": cloud.shape[0],
            "north": round(grid.north - j0 * grid.step, 4), "west": round(grid.west + i0 * grid.step, 4), "step": grid.step,
            "z0": Z0, "dz": DZ, "planes": ["cloud", "dbz"], "no_data": NO_DATA, "max_dbz": int(dbz.max()) if dbz.size else 0}
    head.update(meta)
    h = json.dumps(head, separators=(",", ":")).encode()
    return struct.pack("<I", len(h)) + h + np.ascontiguousarray(cloud).tobytes() + np.ascontiguousarray(dbz).tobytes()


def unpack(body):
    """(header, cloud, dbz) from an answer; for tests and tools."""
    n = struct.unpack("<I", body[:4])[0]
    head = json.loads(body[4:4 + n])
    shape = (head["nz"], head["ny"], head["nx"])
    size = shape[0] * shape[1] * shape[2]
    planes = np.frombuffer(body, np.uint8, 2 * size, 4 + n)
    if len(body) != 4 + n + 2 * size:
        raise ValueError("wrong length")
    return head, planes[:size].reshape(shape), planes[size:].reshape(shape)


class Volume:
    """One built picture of the whole grid, with its national answer ready and areas cut out on request."""

    def __init__(self, cloud, dbz, grid, meta):
        self.cloud, self.dbz, self.grid, self.meta = cloud, dbz, grid, meta
        self.time = datetime.fromisoformat(meta["time"].replace("Z", "+00:00"))
        self.us = gzip.compress(pack(cloud, dbz, grid, meta), 5)

    def area(self, lat, lon, nm):
        """The answer for a square around a circle, or None outside the grid."""
        g = self.grid
        half = nm * 1.15 / 60
        half_lon = half / math.cos(math.radians(lat))
        j0, j1 = int((g.north - lat - half) / g.step), math.ceil((g.north - lat + half) / g.step)
        i0, i1 = int((lon - half_lon - g.west) / g.step), math.ceil((lon + half_lon - g.west) / g.step)
        j0, i0, j1, i1 = max(0, j0), max(0, i0), min(g.ny, j1 + 1), min(g.nx, i1 + 1)
        if j1 - j0 < 2 or i1 - i0 < 2:
            return None
        cut = (slice(None), slice(j0, j1), slice(i0, i1))
        return pack(self.cloud[cut], self.dbz[cut], g, self.meta, j0, i0)


def _iso(t):
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Cloud3D:
    def __init__(self, clouds=None, storms=None, grid=None, load=goes._get, sat=None):
        self.clouds, self.storms, self.grid, self._load = clouds, storms, grid or goes.Grid(), load
        self.sat = sat                      # satclouds.SatClouds, if it runs: its GOES-East file is used rather than fetched twice
        self.volume = None
        self.error = False
        self._keys = {}                     # what was last downloaded, per satellite and product
        self._views = {}
        self._wanted = 0.0
        self._wake = threading.Event()
        self._cache, self._lock = OrderedDict(), threading.Lock()

    def current(self):
        """The newest picture if it is recent enough to show, else None. Asking keeps the downloads (and the radar's) going."""
        self._wanted = time.time()
        self._wake.set()
        if self.storms is not None:
            self.storms.current()
        v = self.volume
        return v if v and time.time() - v.time.timestamp() < MAX_AGE_S else None

    def answer(self, vol, lat, lon, nm):
        key = vol.time, vol.meta.get("radar_time"), lat, lon, next((r for r in RADII if nm <= r), RADII[-1])
        with self._lock:
            if key not in self._cache:
                body = vol.area(lat, lon, key[4])
                self._cache[key] = body and gzip.compress(body, 5)
                while len(self._cache) > CACHE_MAX:
                    self._cache.popitem(last=False)
            self._cache.move_to_end(key)
            return self._cache[key]

    def _fetch(self, side, bucket, product, decode):
        """The newest file of a product from one satellite, decoded; the last one again if nothing is newer."""
        key = goes.latest(bucket, product, load=self._load)
        if self._keys.get((side, product)) != key:
            sat = self.sat
            data = sat.data if sat is not None and sat.data is not None and sat.key == key else None    # same file satclouds.py already has
            self._views[side, product] = decode(data if data is not None else self._load(f"https://{bucket}.s3.amazonaws.com/{key}"))
            self._keys[side, product] = key
        return self._views[side, product]

    def _radar(self):
        s = self.storms.scan if self.storms is not None else None
        if s is None or time.time() - s.time.timestamp() > RADAR_MAX_AGE_S or not getattr(s, "us_levels", None):
            return None, None
        north = s.north - (10 - 1) / 2 * s.step        # storms.US_CELLS cells become one
        west = s.west + (10 - 1) / 2 * s.step
        g = self.grid
        first = next(iter(s.us_levels.values()))
        if first.shape != (g.ny, g.nx) or abs(north - g.north) > 1e-3 or abs(west - g.west) > 1e-3:
            logging.warning("cloud3d: the radar grid has moved; leaving the radar out")
            return None, None
        return s.us_volume(Z0, DZ, NZ), s.time

    def refresh(self):
        """Downloads what's new and rebuilds the picture if anything changed. Returns True if it did."""
        before = dict(self._keys)
        ccl, acha = [], []
        for side, bucket in goes.SATELLITES.items():
            try:
                ccl.append(self._fetch(side, bucket, "ABI-L2-CCLC", goes.decode_ccl))
            except Exception as e:                      # one satellite down: the other still covers most of the country
                logging.warning("cloud3d: %s cloud layers: %s: %s", side, type(e).__name__, e)
                continue
            try:
                acha.append(self._fetch(side, bucket, "ABI-L2-ACHAC", goes.decode_acha))
            except Exception as e:
                logging.info("cloud3d: %s cloud tops: %s", side, type(e).__name__)
        if not ccl:
            raise ValueError("no satellite data")
        radar, radar_time = self._radar()
        reports = self.clouds.reports if self.clouds is not None else []
        v = self.volume
        if v and self._keys == before and v.meta.get("radar_time") == (radar_time and _iso(radar_time)) and v.meta.get("metars_loaded") == getattr(self.clouds, "loaded", None):
            return False
        cf = goes.bands(ccl, self.grid)
        top = goes.tops(acha, self.grid) if acha else None
        cloud, dbz, n = build(cf, top, reports, self.grid, radar)
        meta = {"time": _iso(min(f.time for f in ccl)), "satellites": [_iso(f.time) for f in ccl],
                "radar_time": radar_time and _iso(radar_time), "airports": n, "metars_loaded": getattr(self.clouds, "loaded", None),
                "attribution": ATTRIBUTION}
        self.volume = Volume(cloud, dbz, self.grid, meta)
        return True

    def run(self):
        fails = 0
        while True:
            self._wake.wait()
            if time.time() - self._wanted > WATCH_S:
                self._wake.clear()
                if time.time() - self._wanted > WATCH_S:
                    self.volume, self._views, self._keys = None, {}, {}
                    with self._lock:
                        self._cache.clear()
                    logging.info("cloud3d: idle")
                    continue
            try:
                t = time.time()
                if self.refresh():
                    logging.info("cloud3d: built %s in %.1f s", self.volume.meta["time"], time.time() - t)
                fails, self.error = 0, False
            except Exception as e:
                fails, self.error = fails + 1, True
                if fails in (1, 10):
                    logging.warning("cloud3d: %s: %s", type(e).__name__, e)
            time.sleep(EVERY_S if not fails else min(RETRY_S * fails, 900))

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
        return self


if __name__ == "__main__":
    from clouds import Clouds
    c = Clouds()
    c.load()
    try:
        from storms import Storms, Scan, latest as radar_latest
        s = Storms()
        s.scan = Scan(radar_latest())
    except Exception as e:
        print("radar left out:", type(e).__name__, e)
        s = None
    t = time.time()
    m = Cloud3D(c, s)
    m.refresh()
    v = m.volume
    print(f"Built in {time.time() - t:.1f} s: {len(v.us) / 1e6:.2f} MB for the whole country;", json.dumps(v.meta))
    a = m.answer(v, 39.9, -105.1, 60)
    print(f"Denver, 60 nm: {len(a) / 1e3:.0f} KB")
