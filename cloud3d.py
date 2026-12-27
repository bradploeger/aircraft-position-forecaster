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

The loop: every picture is also kept for HISTORY_S (about 1 MB each), so viewers can play the last eight hours, and
motion.py works out from them how the weather is moving, which viewers use to move smoothly between pictures and
to run them up to an hour ahead. When someone comes back after a quiet spell, the missing pictures are built from
NOAA's archives (the satellites' and the radar's files stay online), with the airport reports of the moment.
With object storage set up (objstore.py, publish.py), the national picture, the loop and its list are published there
for viewers to read straight from the bucket, and the loop is read back from it after a restart.

Answer: a 4-byte little-endian header length, a JSON header, then two planes of one byte per cell, each west to east,
then north to south, then bottom to top: cloud fraction in percent (0-100, 255 = no satellite data), then radar
reflectivity in dBZ (0 = no echo). The header says {nx, ny, nz, north, west, step, z0, dz, time, ...}: north and west
are the first cell's centre in degrees, z0 and dz are km above sea level. A cell reaches dz/2 below and above its
height, except the lowest, which reaches down to sea level.
"""
from __future__ import annotations
import gzip, json, logging, math, struct, threading, time, zlib
from collections import OrderedDict
from datetime import datetime, timezone
import numpy as np
import goes
import motion
from memory import BUILD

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
HISTORY_S = 8 * 3600                # pictures kept for the loop: about 96, 1 MB each
FIELDS_S = 3600                     # motion.py's inputs are kept this long (motion only compares recent pictures); older ones are rebuilt if needed
FRAME_GAP_S = 150                   # a past picture is built where the loop has a gap wider than this (they come every 5 minutes)
MOTION_SPAN_S = (9 * 60, 31 * 60)   # motion is measured between the newest picture and one this much older (15 minutes is best)
FORECAST_MIN = 60                   # how far ahead viewers may run the motion
STORE_PREFIX = "msclo/frames/"      # where the loop is kept in object storage: msclo/frames/20261225T1931Z.bin.gz (publish.py)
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
    vol = np.empty((NZ, ny, nx), cf.dtype)
    ceiling = np.where(np.isfinite(top) & (top > goes.BAND_BOTTOMS_KM[-1]), top, goes.BAND_TOP_KM)
    known, above = np.isfinite(top), top + TOP_MARGIN_KM
    for k in range(NZ):                          # a layer at a time, to need less memory
        layer, bottom = vol[k], z[k] - DZ / 2
        layer[:] = cf[band[k]]
        layer[bottom > ceiling] = 0
        layer[known & (bottom > above) & np.isfinite(layer)] = 0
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
    cloud = np.empty(vol.shape, np.uint8)
    for k, v in enumerate(vol):
        cloud[k] = np.where(np.isfinite(v), np.rint(np.clip(v, 0, 1) * 100), NO_DATA)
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
    return b"".join((struct.pack("<I", len(h)), h, np.ascontiguousarray(cloud), np.ascontiguousarray(dbz)))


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


def frame_id(t):
    """A picture's name in the loop's URLs: 20261225T1931Z."""
    return t.astimezone(timezone.utc).strftime("%Y%m%dT%H%MZ")


class Frame:
    """One picture in the loop: its national answer, and what motion.py needs from it (worked out when first asked for).
    Both are let go once the picture is older than FIELDS_S, so eight hours of pictures stay small; the answer only if
    `load` can read it back from object storage."""

    def __init__(self, volume: Volume = None, us: bytes = None, load=None):
        self._fields, self._load = None, load
        self.stored = volume is None and load is not None       # it came from object storage
        if volume is None:                  # from a saved answer: only the header is read now
            z = zlib.decompressobj(31)
            body = z.decompress(us, 4096)
            n = struct.unpack("<I", body[:4])[0]
            if len(body) < 4 + n:
                body += z.decompress(z.unconsumed_tail, 4 + n - len(body))
            head = json.loads(body[4:4 + n])
            self.time = datetime.fromisoformat(head["time"].replace("Z", "+00:00"))
            self._us, self.radar = us, head.get("radar_time") is not None
        else:
            self.time, self._us, self.radar = volume.time, volume.us, volume.meta.get("radar_time") is not None
            self._fields = motion.fields(volume.cloud, volume.dbz, Z0, DZ)

    @property
    def us(self):
        us = self._us
        return us if us is not None else self._load()

    @property
    def fields(self):
        if self._fields is None:
            _, cloud, dbz = unpack(gzip.decompress(self.us))
            self._fields = motion.fields(cloud, dbz, Z0, DZ)
        return self._fields

    def forget(self, saved):
        """saved: the national answer is in object storage by now."""
        self._fields = None
        if saved and self._load is not None:
            self._us = None


class Cloud3D:
    def __init__(self, clouds=None, storms=None, grid=None, load=goes._get, sat=None, publisher=None):
        self.clouds, self.storms, self.grid, self._load = clouds, storms, grid or goes.Grid(), load
        self.sat = sat                      # satclouds.SatClouds, if it runs: its GOES-East file is used rather than fetched twice
        self.volume = None
        self.error = False
        self._keys = {}                     # what was last downloaded, per satellite and product
        self._views = {}
        self._wanted = 0.0
        self._wake = threading.Event()
        self._cache, self._lock = OrderedDict(), threading.Lock()
        self.frames = OrderedDict()         # frame_id -> Frame, oldest first
        self.motion = motion.Motion()
        self._frames_lock = threading.Lock()
        self._backfilling = 0               # past pictures still to build
        self._backfill = threading.Event()
        self.pub = publisher                # publish.Publisher, or None to keep the loop in memory only
        self.store = publisher.store if publisher is not None else None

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

    # ---- the loop

    def _loader(self, t):
        """How to read a past picture's answer back from object storage, or None without one."""
        key = f"{STORE_PREFIX}{frame_id(t)}.bin.gz"
        return (lambda: self.store.get(key)) if self.store is not None else None

    def _forget_old(self):
        """With the frames lock held: pictures older than FIELDS_S keep only what the list needs."""
        old = time.time() - FIELDS_S
        for k, f in self.frames.items():
            if f.time.timestamp() < old:
                f.forget(saved=f.stored or (self.pub is not None and self.pub.saved(k)))

    def add(self, volume: Volume):
        """Keeps a picture for the loop (replacing one of the same satellite time, which a newer radar scan rebuilds) and
        updates the motion if it's the newest."""
        f = Frame(volume, load=self._loader(volume.time))
        with self._frames_lock:
            key = frame_id(f.time)
            if self.pub:
                self.pub.frame(key, volume.us)
            self.frames[key] = f
            self.frames = OrderedDict(sorted(self.frames.items(), key=lambda kv: kv[1].time))
            cutoff = time.time() - HISTORY_S
            self._forget_old()
            for k in [k for k, v in self.frames.items() if v.time.timestamp() < cutoff]:
                del self.frames[k]
                if self.pub:
                    self.pub.drop_frame(k)
            newest = list(self.frames.values())[-1]
            if newest is f:
                self._update_motion()
            if self.pub:
                if newest is f:
                    self.pub.clouds(volume.us)
                self.pub.frames(self._doc())

    def _update_motion(self):
        frames = list(self.frames.values())
        new = frames[-1]
        older = [f for f in frames[:-1] if MOTION_SPAN_S[0] <= (new.time - f.time).total_seconds() <= MOTION_SPAN_S[1]]
        if not older:
            older = [f for f in frames[:-1] if 240 <= (new.time - f.time).total_seconds() <= FIELDS_S]   # hours apart says nothing about motion
        if not older:
            return
        old = min(older, key=lambda f: abs((new.time - f.time).total_seconds() - 15 * 60))
        try:
            before, after = old.fields, new.fields
        except Exception as e:                          # after a long gap they're in object storage, and that didn't answer
            logging.info("cloud3d: motion: %s", type(e).__name__)
            return
        self.motion.update(before, after, (new.time - old.time).total_seconds() / 60, new.time)

    def frames_doc(self):
        """The loop's contents for /v2/clouds/us/frames. Asking counts as watching, like current()."""
        self.current()
        with self._frames_lock:
            return self._doc()

    def _doc(self):
        """frames_doc, with the frames lock held."""
        cutoff = time.time() - HISTORY_S
        frames = [(k, f) for k, f in self.frames.items() if f.time.timestamp() >= cutoff]
        m = self.motion.doc(self.grid)
        return {"frames": [{"id": k, "time": _iso(f.time), "radar": f.radar} for k, f in frames],
                "motion": m, "motion_time": self.motion.time and _iso(self.motion.time), "forecast_min": FORECAST_MIN,
                "backfilling": self._backfilling, "now": int(time.time())}

    def frame(self, key):
        """A past picture's national answer (gzipped), or None if it isn't in the loop."""
        f = self.frames.get(key)
        try:
            return f.us if f is not None else None
        except Exception as e:                          # it's in object storage, and that didn't answer
            logging.info("cloud3d: saved picture %s: %s", key, type(e).__name__)
            return None

    def _past(self, when):
        """Builds the picture of a past satellite time from the archives. The airport reports are today's."""
        ccl, acha = [], []
        for side, bucket in goes.SATELLITES.items():
            try:
                ccl.append(goes.decode_ccl(self._load(f"https://{bucket}.s3.amazonaws.com/{goes.at(bucket, 'ABI-L2-CCLC', when, self._load)}")))
            except Exception as e:
                logging.info("cloud3d: past %s cloud layers: %s", side, type(e).__name__)
                continue
            try:
                acha.append(goes.decode_acha(self._load(f"https://{bucket}.s3.amazonaws.com/{goes.at(bucket, 'ABI-L2-ACHAC', when, self._load)}")))
            except Exception as e:
                logging.info("cloud3d: past %s cloud tops: %s", side, type(e).__name__)
        if not ccl:
            raise ValueError("no satellite data")
        radar, radar_time = None, None
        if self.storms is not None:
            import storms
            try:
                t, levels, north, west, step = storms.pooled_at(storms.stamp_at(when, self._load), Z0 + DZ * (NZ - 1), self._load)
                g = self.grid
                first = next(iter(levels.values()))
                if first.shape == (g.ny, g.nx) and abs(north - g.north) < 1e-3 and abs(west - g.west) < 1e-3 and (when - t).total_seconds() < 600:
                    radar, radar_time = storms.pooled_volume(levels, Z0, DZ, NZ), t
            except Exception as e:
                logging.info("cloud3d: past radar: %s: %s", type(e).__name__, e)
        reports = self.clouds.reports if self.clouds is not None else []
        return self._build(ccl, acha, reports, radar, radar_time, {"past": True})

    def _build(self, ccl, acha, reports, radar, radar_time, more=None):
        with BUILD:
            cf = goes.bands(ccl, self.grid)
            top = goes.tops(acha, self.grid) if acha else None
            cloud, dbz, n = build(cf, top, reports, self.grid, radar)
            meta = {"time": _iso(min(f.time for f in ccl)), "satellites": [_iso(f.time) for f in ccl],
                    "radar_time": radar_time and _iso(radar_time), "airports": n, "metars_loaded": getattr(self.clouds, "loaded", None),
                    "attribution": ATTRIBUTION, **(more or {})}
            return Volume(cloud, dbz, self.grid, meta)

    def missing(self, now=None):
        """GOES-East scan times in the loop's window that no kept picture is near, newest first."""
        now = datetime.now(timezone.utc) if now is None else now
        start = datetime.fromtimestamp(now.timestamp() - HISTORY_S + 60, timezone.utc)
        have = [f.time.timestamp() for f in list(self.frames.values())]
        scans = goes.times(goes.SATELLITES["east"], "ABI-L2-CCLC", start, now, self._load)
        return [t for t in reversed(scans) if all(abs(t.timestamp() - h) > FRAME_GAP_S for h in have)]

    def backfill(self):
        """Fills the loop's gaps from the archives, newest first, while someone is watching."""
        try:
            todo = self.missing()
        except Exception as e:
            logging.info("cloud3d: backfill listing: %s", type(e).__name__)
            return
        if not todo:
            return
        newest = max((f.time for f in list(self.frames.values())), default=None)
        todo = [t for t in todo if newest is None or t < newest]
        self._backfilling = len(todo)
        t0, done = time.time(), 0
        for when in todo:
            if time.time() - self._wanted > WATCH_S:
                break
            try:
                v = self._past(when)
                with BUILD:
                    f = Frame(v, load=self._loader(v.time))
                if self.pub:
                    self.pub.frame(frame_id(f.time), f.us)
                with self._frames_lock:
                    self._forget_old()
                    self.frames[frame_id(f.time)] = f
                    self.frames = OrderedDict(sorted(self.frames.items(), key=lambda kv: kv[1].time))
                done += 1
            except Exception as e:
                logging.info("cloud3d: past picture %s: %s: %s", when.strftime("%H:%M"), type(e).__name__, e)
            self._backfilling -= 1
        self._backfilling = 0
        with self._frames_lock:
            if len(self.frames) > 1:
                self._update_motion()
            if self.pub:
                self.pub.frames(self._doc())
        logging.info("cloud3d: built %d past pictures in %.0f s", done, time.time() - t0)

    def restore(self):
        """Reads the loop back from object storage (after a restart) and clears out pictures too old to keep."""
        if self.store is None:
            return 0
        cutoff = time.time() - HISTORY_S
        n = 0
        for key in self.store.list(STORE_PREFIX):
            k = key[len(STORE_PREFIX):].split(".")[0]
            try:
                t = datetime.strptime(k, "%Y%m%dT%H%MZ").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            try:
                if t.timestamp() < cutoff - 600:
                    self.store.delete(key)
                elif k not in self.frames:
                    f = Frame(us=self.store.get(key), load=lambda key=key: self.store.get(key))
                    with self._frames_lock:
                        self.frames[k] = f
                        self._forget_old()
                        self.frames = OrderedDict(sorted(self.frames.items(), key=lambda kv: kv[1].time))
                    n += 1
            except Exception as e:
                logging.info("cloud3d: saved picture %s: %s", k, type(e).__name__)
        with self._frames_lock:
            if len(self.frames) > 1:
                self._update_motion()
            if self.pub:
                self.pub.frames(self._doc())
        return n

    def _backfill_loop(self):
        if self.store is not None:
            try:
                n = self.restore()
                logging.info("cloud3d: read %d saved pictures from object storage", n)
            except Exception as e:
                logging.warning("cloud3d: reading the saved loop: %s: %s", type(e).__name__, e)
        while True:
            self._backfill.wait()
            self._backfill.clear()
            self.backfill()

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
        self.volume = self._build(ccl, acha, reports, radar, radar_time)
        del radar
        with BUILD:
            self.add(self.volume)
        return True

    def run(self):
        fails = 0
        while True:
            self._wake.wait()
            if time.time() - self._wanted > WATCH_S:
                self._wake.clear()
                if time.time() - self._wanted > WATCH_S:
                    self.volume, self._views, self._keys = None, {}, {}      # the loop is kept: its gaps are filled when someone's back
                    with self._lock:
                        self._cache.clear()
                    logging.info("cloud3d: idle")
                    continue
            try:
                t = time.time()
                if self.refresh():
                    logging.info("cloud3d: built %s in %.1f s", self.volume.meta["time"], time.time() - t)
                    if not self._backfilling:
                        self._backfill.set()
                fails, self.error = 0, False
            except Exception as e:
                fails, self.error = fails + 1, True
                if fails in (1, 10):
                    logging.warning("cloud3d: %s: %s", type(e).__name__, e)
            time.sleep(EVERY_S if not fails else min(RETRY_S * fails, 900))

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
        threading.Thread(target=self._backfill_loop, daemon=True).start()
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
