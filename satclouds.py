#!/usr/bin/env python3
"""
Live cloud cover from the GOES-East satellite, for SkyTag's "above clouds" check.

NOAA's Cloud Cover Layers product (ABI-L2-CCLC) gives the share of the sky covered by cloud in five height bands above
sea level, over the lower 48, in cells about 10 km across, every 5 minutes, day and night. Airport reports are up to an
hour old and only describe the sky over the airport; this shows where cloud is right now, everywhere. It's built from
cloud tops, so it says which band the cloud is in but not where its base is: airport reports still give that.

Each new file (about 400 KB) is downloaded from NOAA Open Data on AWS, put on a plain 0.1 degree latitude/longitude grid
and kept in memory; answers are cut from it. NOAA sees one download per scan and never learns where anyone is.
"""
from __future__ import annotations
import base64, io, logging, math, re, threading, time, urllib.request
from datetime import datetime, timedelta, timezone
import numpy as np
from memory import BUILD

try:
    import h5py
except ImportError:          # optional: without it the cloud reports still work, just without the satellite
    h5py = None

BUCKET = "https://noaa-goes19.s3.amazonaws.com"      # GOES-East; its CONUS sector covers the lower 48
PRODUCT = "ABI-L2-CCLC"
USER_AGENT = "arkturis-forecaster/1"
EVERY_S = 150                # look for a new scan this often; one comes every 5 minutes
RETRY_S = 60
MAX_AGE_S = 15 * 60          # an older scan isn't served as current
MAX_BYTES = 8_000_000
BANDS_FT = [0, 5000, 10000, 18000, 24000]    # bottom of each band, feet above sea level; the last goes to the top of the sky
BOX = (23.0, 51.0, -127.5, -64.0)            # south, north, west, east: the same area as the traffic feed
STEP = 0.1                   # degrees
NONE = 255                   # no reading for this cell
ATTRIBUTION = "NOAA GOES-East ABI Cloud Cover Layers"


def _get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=30) as r:
        return r.read(MAX_BYTES)


def latest(now=None, get=_get):
    """Key of the newest scan, looking back over the last two hours."""
    now = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc)
    for back in range(3):
        t = now - timedelta(hours=back)
        prefix = f"{PRODUCT}/{t:%Y}/{t.timetuple().tm_yday:03d}/{t:%H}/"
        keys = re.findall(r"<Key>([^<]+\.nc)</Key>", get(f"{BUCKET}/?list-type=2&prefix={prefix}").decode())
        if keys:
            return max(keys, key=lambda k: re.search(r"_s(\d{14})", k)[1])
    return None


def scan_time(key):
    """Scan start in seconds since 1970, from a file name like ..._s20263591831174_... (year, day of year, hhmmss, tenths)."""
    s = re.search(r"_s(\d{4})(\d{3})(\d{2})(\d{2})(\d{2})", key)
    y, d, hh, mm, ss = (int(x) for x in s.groups())
    return (datetime(y, 1, 1, tzinfo=timezone.utc) + timedelta(days=d - 1, hours=hh, minutes=mm, seconds=ss)).timestamp()


def to_fixed_grid(lat, lon, proj):
    """Latitude and longitude (degrees, arrays) to GOES fixed-grid scan angles x, y in radians (GOES-R PUG, section 4.2.8)."""
    a, b, h, lon0 = proj["a"], proj["b"], proj["h"] + proj["a"], math.radians(proj["lon0"])
    lat, lon = np.radians(lat), np.radians(lon)
    phi = np.arctan((b * b) / (a * a) * np.tan(lat))
    e2 = (a * a - b * b) / (a * a)
    r = b / np.sqrt(1 - e2 * np.cos(phi) ** 2)
    sx = h - r * np.cos(phi) * np.cos(lon - lon0)
    sy = -r * np.cos(phi) * np.sin(lon - lon0)
    sz = r * np.sin(phi)
    x = np.arcsin(-sy / np.sqrt(sx * sx + sy * sy + sz * sz))
    y = np.arctan(sz / sx)
    seen = h * (h - sx) >= sy * sy + (a * a) / (b * b) * sz * sz      # on the side of the Earth the satellite can see
    return x, y, seen


def _scaled(v):
    a = v[()].astype(np.float64)
    return a * float(np.ravel(v.attrs.get("scale_factor", 1.0))[0]) + float(np.ravel(v.attrs.get("add_offset", 0.0))[0])


def decode(data):
    """One Cloud Cover Layers file -> uint8 percent cover [band, row, col] on the 0.1 degree grid, rows north to south.
    NONE where there's no reading."""
    if h5py is None:
        raise RuntimeError("h5py isn't installed")
    with h5py.File(io.BytesIO(data), "r") as f:
        x, y = _scaled(f["x"]), _scaled(f["y"])
        p = f["goes_imager_projection"].attrs
        one = lambda k: float(np.ravel(p[k])[0])
        proj = {"a": one("semi_major_axis"), "b": one("semi_minor_axis"), "h": one("perspective_point_height"),
                "lon0": one("longitude_of_projection_origin")}
        bands = [f[f"CF{i}"][()] for i in range(1, len(BANDS_FT) + 1)]
        bad = f["DQF"][()] >= 2 if "DQF" in f else np.zeros(bands[0].shape, bool)
        # "Bad quality" mostly marks clear sky, where there are no layers to find: total cover 0 means clear in every band.
        clear = f["TCF"][()] == 0 if "TCF" in f else np.zeros(bands[0].shape, bool)
    lats = BOX[1] - STEP / 2 - STEP * np.arange(round((BOX[1] - BOX[0]) / STEP))
    lons = BOX[2] + STEP / 2 + STEP * np.arange(round((BOX[3] - BOX[2]) / STEP))
    gx, gy, seen = to_fixed_grid(lats[:, None], lons[None, :], proj)
    # Nearest cell of the satellite's grid. x grows to the east and y to the north; both are evenly spaced.
    col = np.rint((gx - x[0]) / (x[1] - x[0])).astype(np.int64)
    row = np.rint((gy - y[0]) / (y[1] - y[0])).astype(np.int64)
    inside = seen & (col >= 0) & (col < len(x)) & (row >= 0) & (row < len(y))
    col, row = np.clip(col, 0, len(x) - 1), np.clip(row, 0, len(y) - 1)
    out = np.full((len(BANDS_FT), len(lats), len(lons)), NONE, np.uint8)
    for i, cf in enumerate(bands):
        v = cf[row, col]
        ok = inside & (v <= 100) & ~bad[row, col]
        out[i][ok] = v[ok]
        out[i][inside & clear[row, col]] = 0
    return out


class Scan:
    def __init__(self, cover, t):
        self.cover, self.t = cover, t

    def area(self, lat, lon, nm):
        """The cells within nm of a point (as a box), or None if it's outside the grid."""
        dlat = nm / 60
        dlon = nm / (60 * max(math.cos(math.radians(lat)), 0.05))
        ny, nx = self.cover.shape[1:]
        r0 = max(0, int(math.floor((BOX[1] - (lat + dlat)) / STEP)))
        r1 = min(ny, int(math.ceil((BOX[1] - (lat - dlat)) / STEP)))
        c0 = max(0, int(math.floor((lon - dlon - BOX[2]) / STEP)))
        c1 = min(nx, int(math.ceil((lon + dlon - BOX[2]) / STEP)))
        if r0 >= r1 or c0 >= c1:
            return None
        cut = np.ascontiguousarray(self.cover[:, r0:r1, c0:c1])
        if (cut == NONE).all():
            return None
        return {
            "t": int(self.t), "north": round(BOX[1] - r0 * STEP, 4), "west": round(BOX[2] + c0 * STEP, 4), "step": STEP,
            "nx": c1 - c0, "ny": r1 - r0, "bands_ft": BANDS_FT,
            "cover": base64.b64encode(cut.tobytes()).decode(),      # percent, band by band, rows north to south; 255 = none
            "attribution": ATTRIBUTION,
        }


class SatClouds:
    def __init__(self, get=_get):
        self._get, self.scan, self.key, self.error = get, None, None, None
        self.data = None             # the newest file as downloaded, which cloud3d.py reuses instead of downloading it again

    def current(self):
        s = self.scan
        return s if s is not None and time.time() - s.t < MAX_AGE_S else None

    def load(self):
        key = latest(get=self._get)
        if key is None:
            raise ValueError("no scans in the last two hours")
        if key == self.key:
            return False
        data = self._get(f"{BUCKET}/{key}")
        with BUILD:
            self.scan, self.key, self.data = Scan(decode(data), scan_time(key)), key, data
        return True

    def run(self):
        fails = 0
        while True:
            try:
                if self.load() and fails:
                    logging.info("satellite clouds: back, scan of %s", time.strftime("%H:%M", time.gmtime(self.scan.t)))
                fails, self.error = 0, None
            except Exception as e:
                fails += 1
                self.error = f"{type(e).__name__}: {e}"
                if fails in (1, 10):
                    logging.warning("satellite clouds: %s", self.error)
            time.sleep(EVERY_S if not fails else min(RETRY_S * fails, 1800))

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
        return self


if __name__ == "__main__":
    s = SatClouds()
    s.load()
    c = s.scan.cover
    seen = c[0] != NONE
    print(f"scan {time.strftime('%Y-%m-%d %H:%M', time.gmtime(s.scan.t))} UTC, {seen.mean():.0%} of the grid seen;",
          "mean cover by band:", [round(float(c[i][seen].mean())) for i in range(len(BANDS_FT))])
