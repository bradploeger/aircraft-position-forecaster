#!/usr/bin/env python3
"""
3D weather radar for the lower 48, southern Canada and the edge of Mexico, from the National Weather Service's MRMS mosaic (every NEXRAD radar and Canada's merged onto
one grid about every 2 minutes).

A whole scan is about 30 MB, so nothing is downloaded until someone asks for storms, and downloads stop again
WATCH_S after the last request. Each scan covers the whole country, so NOAA never learns where anyone is looking.
The newest scan is kept in memory as small compressed tiles (most are empty) and cut down to the area asked for.

Answer: a 4-byte little-endian header length, a JSON header, then one byte of dBZ per cell (0 = no echo), west to
east, then north to south, then bottom to top. The header says {nx, ny, nz, north, west, step, z0, dz, time}:
north and west are the first cell's centre in degrees, z0 and dz are km above sea level.
"""
from __future__ import annotations
import gzip, io, json, logging, math, re, struct, threading, time, urllib.request, zlib
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import numpy as np
from PIL import Image
from memory import BUILD

BUCKET = "https://noaa-mrms-pds.s3.amazonaws.com"      # NOAA Open Data on AWS
USER_AGENT = "arkturis-forecaster/1"
LEVELS = [k / 2 for k in range(1, 19)] + [float(k) for k in range(10, 20)]    # km above sea level; the mosaic's 0.25 km steps are skipped
DZ = 0.5                     # answers use even steps: the levels missing above 9 km are averaged from their neighbours
NZ = 38                      # 0.5 to 19 km
EVERY_S = 240                # at most one download this often
WATCH_S = 600                # keep downloading this long after the last request
RETRY_S = 60
MAX_AGE_S = 20 * 60          # an older scan isn't shown as current weather
MAX_BYTES = 80_000_000
TILE = 250                   # cells on a tile's side
RADII = (30, 60, 100, 150)   # nm; requests are rounded up to one of these, so they share answers
US_CELLS = 10                # the whole-country answer: 10 x 10 cells (0.1 degree) become one, in 1 km layers
CACHE_MAX = 24
SEEN_KM = 5.0                # a place where no radar sees anything up to here has no radar, rather than no rain
ATTRIBUTION = "NOAA/NWS Multi-Radar/Multi-Sensor System (MRMS)"


def _get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=30) as r:
        return r.read(MAX_BYTES)


def _prefix(level, stamp):
    return f"CONUS/MergedReflectivityQC_{level:05.2f}/{stamp[:8]}/MRMS_MergedReflectivityQC_{level:05.2f}_{stamp}"


def latest(now=None):
    """Time stamp (YYYYMMDD-HHMMSS) of the newest complete scan. The top level is published last."""
    now = datetime.now(timezone.utc) if now is None else now
    for back in (0, 1):
        hour = (now - timedelta(hours=back)).strftime("%Y%m%d-%H")
        found = re.findall(r"_(\d{8}-\d{6})\.grib2\.gz</Key>", _get(f"{BUCKET}/?list-type=2&prefix={_prefix(LEVELS[-1], hour)}").decode())
        if found:
            return max(found)
    raise ValueError("no recent scan")


def stamp_at(when, load=_get):
    """Time stamp of the last complete scan made no later than `when`, for building past pictures."""
    for back in (0, 1):
        hour = (when - timedelta(hours=back)).strftime("%Y%m%d-%H")
        found = [s for s in re.findall(r"_(\d{8}-\d{6})\.grib2\.gz</Key>", load(f"{BUCKET}/?list-type=2&prefix={_prefix(LEVELS[-1], hour)}").decode())
                 if datetime.strptime(s, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc) <= when]
        if found:
            return max(found)
    raise ValueError(f"no scan before {when:%H:%M}")


def pooled_volume(us_levels, z0, dz, nz):
    """(nz, ny, nx) dBZ at heights z0, z0 + dz, ... km from {km: 0.1-degree level}; levels the mosaic skips are averaged
    from the nearest ones above and below, and nothing is made up above its top."""
    ks = sorted(us_levels)
    first = us_levels[ks[0]]
    out = np.zeros((nz,) + first.shape, np.uint8)
    for n in range(nz):
        z = z0 + n * dz
        if z in us_levels:
            out[n] = us_levels[z]
        elif ks[0] < z < ks[-1]:
            lo, hi = max(k for k in ks if k < z), min(k for k in ks if k > z)
            out[n] = (us_levels[lo].astype(np.uint16) + us_levels[hi]) // 2
    return out


def pooled(a):
    """A level at 0.1 degree: the strongest of each US_CELLS x US_CELLS cells."""
    h, w = (n // US_CELLS for n in a.shape)
    return a[:h * US_CELLS, :w * US_CELLS].reshape(h, US_CELLS, w, US_CELLS).max(axis=(1, 3))


def pooled_at(stamp, top_km, load=_get):
    """(time, {km: level max-pooled to 0.1 degree}, north, west, step of the pooled grid) for one past scan, downloading
    only the levels up to top_km (and the one above it, for averaging). Used to fill in MSCLO's loop."""
    want = [k for k in LEVELS if k <= top_km] + [k for k in LEVELS if k > top_km][:1]
    levels = {}
    with ThreadPoolExecutor(3) as ex:
        jobs = OrderedDict((k, ex.submit(load, f"{BUCKET}/{_prefix(k, stamp)}.grib2.gz")) for k in want)
        for k in want:
            data = jobs.pop(k).result()
            with BUILD:
                a, north, west, step = decode(data)
                levels[k] = pooled(a)
                del a
    mid = (US_CELLS - 1) / 2 * step
    t = datetime.strptime(stamp, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
    return t, levels, north - mid, west + mid, step * US_CELLS


def decode(data, seen=None):
    """One MRMS GRIB2 file -> (dBZ as uint8 rows from north to south, north, west, step in degrees). No echo and no radar are
    both 0. seen: a list, which gets a bool array of where any radar reaches at this level, on the coarse (US_CELLS) grid."""
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as z:
        b = z.read(MAX_BYTES)
    if b[:4] != b"GRIB":
        raise ValueError("not GRIB")
    p, grid, pack, png = 16, None, None, None
    while b[p:p + 4] != b"7777":
        n, sec = struct.unpack(">IB", b[p:p + 5])
        if n < 5:
            raise ValueError("bad section")
        s = b[p:p + n]
        if sec == 3:
            if s[12:14] != b"\0\0" or s[71] != 0:
                raise ValueError("unexpected grid")
            nx, ny = struct.unpack(">II", s[30:38])
            la, lo = struct.unpack(">II", s[46:54])
            grid = nx, ny, la / 1e6, lo / 1e6 - 360, struct.unpack(">I", s[63:67])[0] / 1e6
        elif sec == 5:
            _, tmpl, ref, e, d, bits = struct.unpack(">IHfHHB", s[5:20])
            if tmpl != 41 or bits != 16:
                raise ValueError("unexpected packing")
            sign = lambda v: -(v & 0x7FFF) if v & 0x8000 else v       # GRIB integers are sign and magnitude
            pack = ref, 2.0 ** sign(e), 10.0 ** -sign(d)
        elif sec == 6 and s[5] != 255:
            raise ValueError("unexpected bitmap")
        elif sec == 7:
            png = s[5:]
        p += n
    im = Image.open(io.BytesIO(png))
    nx, ny, north, west, step = grid
    if im.size != (nx, ny) or not im.mode.startswith("I;16"):
        raise ValueError("unexpected image")
    ref, two, ten = pack
    dbz = (ref + np.arange(65536) * two) * ten
    lut = np.clip(np.rint(dbz), 0, 80).astype(np.uint8)      # -99 no echo, -999 no coverage -> 0
    reached = dbz > -900
    out = np.empty((ny, nx), np.uint8)
    where = np.zeros((ny // US_CELLS, nx // US_CELLS), bool)
    for j in range(0, ny, TILE):                 # in strips: looking up all 24.5 million cells at once takes 250 MB
        raw = np.asarray(im.crop((0, j, nx, min(j + TILE, ny))))
        out[j:j + TILE] = lut[raw]
        if seen is not None:
            where[j // US_CELLS:(j + TILE) // US_CELLS] = pooled(reached[raw])
    if seen is not None:
        seen.append(where)
    return out, north, west, step


def tiles(a):
    """{(row, column): compressed tile} for the tiles that have any echo."""
    out = {}
    for j in range(0, a.shape[0], TILE):
        for i in range(0, a.shape[1], TILE):
            t = a[j:j + TILE, i:i + TILE]
            if t.any():
                out[j // TILE, i // TILE] = zlib.compress(t.tobytes(), 1)
    return out


class Scan:
    def __init__(self, stamp, load=_get):
        self.time = datetime.strptime(stamp, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
        self.levels = []
        us, seen = {}, []
        self.us_levels = {}                                  # km -> the whole country at 0.1 degree, every level (cloud volume)
        with ThreadPoolExecutor(3) as ex:                    # downloads overlap; decoding stays one level at a time
            jobs = OrderedDict((k, ex.submit(load, f"{BUCKET}/{_prefix(k, stamp)}.grib2.gz")) for k in LEVELS)
            for k in LEVELS:
                data = jobs.pop(k).result()
                with BUILD:
                    a, self.north, self.west, self.step = decode(data, seen if k <= SEEN_KM else None)
                    self.shape = a.shape
                    self.levels.append(tiles(a))
                    self.us_levels[k] = pooled(a)
                    del a
                if k == int(k):
                    us[k] = self.us_levels[k]
        self.seen = np.logical_or.reduce(seen)               # at 0.1 degree: does any radar reach here, up to SEEN_KM?
        mid = (US_CELLS - 1) / 2 * self.step
        self.us = gzip.compress(self._pack(np.stack([us[k] for k in sorted(us)]), self.north - mid, self.west + mid, self.step * US_CELLS, 1.0, 1.0), 5)

    def reaches(self, lat, lon):
        """Does any radar see the air over this point? Most of northern Mexico and the open sea have none."""
        cell = self.step * US_CELLS
        j, i = int((self.north + self.step / 2 - lat) / cell), int((lon - self.west + self.step / 2) / cell)
        return 0 <= j < self.seen.shape[0] and 0 <= i < self.seen.shape[1] and bool(self.seen[j, i])

    def us_volume(self, z0, dz, nz):
        """(nz, ny, nx) dBZ on the 0.1-degree grid at heights z0, z0 + dz, ... km (see pooled_volume)."""
        return pooled_volume(self.us_levels, z0, dz, nz)

    def _pack(self, vol, north, west, step, z0, dz):
        full = np.nonzero(vol.any(axis=(1, 2)))[0]
        vol = vol[:max(2, full[-1] + 2 if len(full) else 2)]   # leave off the empty sky on top
        head = {"nx": vol.shape[2], "ny": vol.shape[1], "nz": len(vol), "north": round(north, 4), "west": round(west, 4), "step": round(step, 4),
                "z0": z0, "dz": dz, "time": self.time.strftime("%Y-%m-%dT%H:%M:%SZ"), "max_dbz": int(vol.max()), "attribution": ATTRIBUTION}
        h = json.dumps(head, separators=(",", ":")).encode()
        return struct.pack("<I", len(h)) + h + vol.tobytes()

    def _crop(self, lv, j0, j1, i0, i1):
        out = np.zeros((j1 - j0, i1 - i0), np.uint8)
        for r in range(j0 // TILE, (j1 - 1) // TILE + 1):
            for c in range(i0 // TILE, (i1 - 1) // TILE + 1):
                z = lv.get((r, c))
                if z is None:
                    continue
                h, w = min(TILE, self.shape[0] - r * TILE), min(TILE, self.shape[1] - c * TILE)
                t = np.frombuffer(zlib.decompress(z), np.uint8).reshape(h, w)
                a, b, d, e = max(j0, r * TILE), min(j1, r * TILE + h), max(i0, c * TILE), min(i1, c * TILE + w)
                out[a - j0:b - j0, d - i0:e - i0] = t[a - r * TILE:b - r * TILE, d - c * TILE:e - c * TILE]
        return out

    def area(self, lat, lon, nm):
        """The answer for a square around a circle, or None outside the mosaic."""
        half = nm * 1.15 / 60                                 # a little past the circle
        k = 1 if nm <= 60 else 2                              # big areas: 2 x 2 cells become one, keeping the strongest
        half_lon = half / math.cos(math.radians(lat))
        j0, j1 = ((self.north - lat + s * half) / self.step for s in (-1, 1))
        i0, i1 = ((lon - self.west + s * half_lon) / self.step for s in (-1, 1))
        j0, i0 = max(0, int(j0)), max(0, int(i0))
        j1, i1 = min(self.shape[0], math.ceil(j1)), min(self.shape[1], math.ceil(i1))
        ny, nx = (j1 - j0) // k, (i1 - i0) // k
        if ny < 2 or nx < 2:
            return None
        vol = np.zeros((NZ, ny, nx), np.uint8)
        for km, lv in zip(LEVELS, self.levels):
            a = self._crop(lv, j0, j0 + ny * k, i0, i0 + nx * k)
            vol[round(km / DZ) - 1] = a if k == 1 else a.reshape(ny, k, nx, k).max(axis=(1, 3))
        for z in range(round(LEVELS[17] / DZ), NZ - 1, 2):     # 9.5, 10.5, ... 18.5 km
            vol[z] = (vol[z - 1].astype(np.uint16) + vol[z + 1]) // 2
        mid = (k - 1) / 2 * self.step
        return self._pack(vol, self.north - j0 * self.step - mid, self.west + i0 * self.step + mid, self.step * k, LEVELS[0], DZ)


class Storms:
    def __init__(self, publisher=None):
        self.pub = publisher                # publish.Publisher: each new national scan is published to object storage
        self.scan = None
        self.error = False
        self._wanted = 0.0
        self._wake = threading.Event()
        self._cache, self._lock = OrderedDict(), threading.Lock()

    def current(self):
        """The newest scan if it is recent enough to show, else None. Asking keeps the downloads going."""
        self._wanted = time.time()
        self._wake.set()
        s = self.scan
        return s if s and time.time() - s.time.timestamp() < MAX_AGE_S else None

    def answer(self, scan, lat, lon, nm):
        """(gzipped answer, or None outside the mosaic), for a rounded point."""
        key = scan.time, lat, lon, next((r for r in RADII if nm <= r), RADII[-1])
        with self._lock:                                      # one at a time, which also bounds memory and CPU
            if key not in self._cache:
                body = scan.area(lat, lon, key[3])
                self._cache[key] = body and gzip.compress(body, 5)
                while len(self._cache) > CACHE_MAX:
                    self._cache.popitem(last=False)
            self._cache.move_to_end(key)
            return self._cache[key]

    def run(self):
        fails = 0
        while True:
            self._wake.wait()
            if time.time() - self._wanted > WATCH_S:
                self._wake.clear()                            # nobody is looking: forget the scan and wait
                if time.time() - self._wanted > WATCH_S:
                    self.scan = None
                    with self._lock:
                        self._cache.clear()
                    logging.info("storms: idle")
                    continue
            try:
                stamp = latest()
                if self.scan is None or datetime.strptime(stamp, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc) > self.scan.time:
                    t = time.time()
                    self.scan = Scan(stamp)
                    logging.info("storms: scan %s in %.0f s", stamp, time.time() - t)
                    if self.pub:
                        self.pub.storms(self.scan.us)
                fails, self.error = 0, False
            except Exception as e:
                fails, self.error = fails + 1, True
                if fails in (1, 10):
                    logging.warning("storms: %s: %s", type(e).__name__, e)
            time.sleep(EVERY_S if not fails else min(RETRY_S * fails, 900))

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
        return self


if __name__ == "__main__":
    t = time.time()
    s = Scan(latest())
    size = sum(len(z) for lv in s.levels for z in lv.values())
    print(f"Scan {s.time:%Y-%m-%d %H:%M:%S} UTC in {time.time() - t:.1f} s; {size / 1e6:.1f} MB in memory")
    for name, body in (("Whole country", gzip.decompress(s.us)), ("Tallahassee", s.area(30.4, -84.4, 60)), ("Tallahassee, wide", s.area(30.4, -84.4, 150))):
        print(f"{name}: {len(gzip.compress(body, 5)) / 1e3:.0f} KB,", body[4:4 + struct.unpack("<I", body[:4])[0]].decode())
