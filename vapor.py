#!/usr/bin/env python3
"""
Water vapor overhead for the lower 48 and the 200 miles past its borders (area.py): how deep the water would be if all
the vapor in the air above a spot were wrung out (precipitable water), from GOES satellites and NOAA's GFS model.

  GOES-East and GOES-West   the ABI Total Precipitable Water product (ABI-L2-TPWC, 10 km, a new one every 5 minutes),
                            used wherever its overall quality flag is good. It only sees where the sky is clear
  GFS                       the model's precipitable water (PWAT, 0.25 degree, the hour nearest now), everywhere else

Each cell says which one it came from. The two aren't blended or adjusted to each other, so a step at a cloud's edge can
be the difference between them and not a real change. Without h5py it's the model alone, without eccodes the satellites alone.

Served at /v2/maps/us/water-vapor and, with object storage on, published as msclo/maps/water-vapor.bin.gz. Binary like the
surface maps (maps.py), on a 0.1 degree grid, with two planes:

  pw       precipitable water in mm: (byte - 1) * 0.35, 0 = no data
  source   1 = GFS model, 2 = satellite, 0 = no data

The point report (point.py) has it as "vapor", with the delay the vapor adds to a GPS signal coming straight down (the
zenith wet delay). That's worked out from the precipitable water and the temperature at the ground, as in Bevis et al. 1992
and 1994: about 6.5 mm of delay per mm of water. A satellite lower in the sky has more, roughly 1 / sin(its height).

Run it on its own to test the downloads.
"""
from __future__ import annotations
import gzip, json, logging, math, struct, threading, time, urllib.error
from datetime import datetime, timedelta, timezone

import numpy as np

import aloft, area, maps
from memory import BUILD

try:
    import goes
except ImportError:         # h5py isn't installed
    goes = None

GRID = maps.FINE
NAME = "water-vapor"
PRODUCT = "ABI-L2-TPWC"
EVERY_S, RETRY_S = 900, 300
SCAN_MAX_S = 3600           # a scan older than this isn't used
MODEL_MAX_S = 3 * 3600      # nor a model hour this far from now
GOOD = 0                    # DQF_Overall: the other values are invalid or degraded retrievals, cloud among them
PW_MAX_MM = 100.0           # the product's own valid range
STEP_MM = 0.35              # of the map's bytes: up to 88.9 mm
MODEL, SATELLITE = 1, 2
SOURCES = {MODEL: "model", SATELLITE: "satellite"}
MM_PER_IN = 25.4
ATTRIBUTION = "NOAA GOES-East and GOES-West ABI Total Precipitable Water, and NOAA/NCEP GFS"
# Bevis et al. 1994, in Pa: the refractivity of water vapor. 1992: the vapor's mean temperature from the ground's
K2, K3, R_VAPOR, RHO_WATER = 0.221, 3739.0, 461.5, 1000.0


def wet_delay_m(pw_mm, temp_c=None):
    """The zenith wet delay in meters. temp_c: at the ground (15 C if it isn't known, which changes the answer by a few percent)."""
    mean_k = 70.2 + 0.72 * ((15.0 if temp_c is None else temp_c) + 273.15)
    return pw_mm / 1000 * 1e-6 * RHO_WATER * R_VAPOR * (K3 / mean_k + K2)


# ---- the satellites

def decode_tpw(data):
    """An ABI-L2-TPW file -> goes.Fixed with field 'pw' in mm, NaN where the retrieval isn't good (cloud, mostly)."""
    f, proj, x0, dx, y0, dy, when = goes._open(data)
    with f:
        v = f["TPW"]
        raw = v[()]
        one = lambda k, d: np.asarray(v.attrs.get(k, [d])).ravel()[0]
        fill = one("_FillValue", 65535)
        bad = raw == fill
        flag = one("_Unsigned", b"false")
        if (flag.decode() if isinstance(flag, bytes) else str(flag)).lower() == "true" and raw.dtype.kind == "i":
            raw = raw.view(raw.dtype.str.replace("i", "u"))         # netCDF's way to store unsigned numbers
        mm = raw.astype(np.float32) * np.float32(one("scale_factor", 1)) + np.float32(one("add_offset", 0))
        bad |= (f["DQF_Overall"][()] != GOOD) | ~(mm >= 0) | (mm > PW_MAX_MM)
        mm[bad] = np.nan
    return goes.Fixed(proj, x0, dx, y0, dy, when, {"pw": mm})


# ---- the model

def runs(now):
    """(run start, forecast hour) to try, newest first, each at the hour nearest now (the GFS has every hour)."""
    return [(run, int((now - run).total_seconds() / 3600 + 0.5)) for run, _ in aloft.runs(now)]


def wanted(idx_text):
    """(first byte, last byte or None) of the precipitable water field, from a .idx file, or None."""
    lines = [l.split(":") for l in idx_text.splitlines() if l.count(":") >= 5]
    for k, f in enumerate(lines):
        if f[3] == "PWAT" and f[4].startswith("entire atmosphere"):
            return int(f[1]), int(lines[k + 1][1]) - 1 if k + 1 < len(lines) else None
    return None


def refine(a):
    """A field on the GFS's 0.25 degree grid -> on GRID, between its four nearest cells."""
    y = np.clip((area.NORTH - GRID.lats()) / aloft.STEP, 0, a.shape[0] - 1)
    x = np.clip((GRID.lons() - area.WEST) / aloft.STEP, 0, a.shape[1] - 1)
    j, i = np.minimum(y.astype(int), a.shape[0] - 2), np.minimum(x.astype(int), a.shape[1] - 2)
    fy, fx = (y - j)[:, None], x - i
    top = a[j][:, i] * (1 - fx) + a[j][:, i + 1] * fx
    low = a[j + 1][:, i] * (1 - fx) + a[j + 1][:, i + 1] * fx
    return (top * (1 - fy) + low * fy).astype(np.float32)


# ---- the map

def combine(sat, model):
    """(mm, source) on GRID: the satellites where they have an answer, the model elsewhere. Either can be None."""
    pw = np.full((GRID.ny, GRID.nx), np.nan, np.float32) if model is None else model.copy()
    source = np.where(np.isfinite(pw), MODEL, 0).astype(np.uint8)
    if sat is not None:
        ok = np.isfinite(sat)
        pw[ok], source[ok] = sat[ok], SATELLITE
    return pw, source


def _stamp(t):
    return None if t is None else f"{t:%Y-%m-%dT%H:%M:%SZ}"


def pack(pw, source, when, scan=None, valid=None, run=None):
    ok = np.isfinite(pw)
    cells = np.zeros(pw.shape, np.uint8)
    cells[ok] = np.clip(np.rint(pw[ok] / STEP_MM + 1), 1, 255)
    head = {"nx": GRID.nx, "ny": GRID.ny, "nz": 1, "north": GRID.north, "west": GRID.west, "step": GRID.step, "planes": ["pw", "source"],
            "units": {"pw": "mm", "source": "code"}, "offset": [1, 0], "scale": [STEP_MM, 1], "no_data": 0,
            "sources": {str(k): v for k, v in SOURCES.items()}, "satellite_pct": round(float((source == SATELLITE).mean()) * 100),
            "time": _stamp(when), "scan": _stamp(scan), "model_valid": _stamp(valid), "run": None if run is None else f"{run:%Y-%m-%dT%H}Z",
            "attribution": ATTRIBUTION, "notice": maps.NOTICE}
    h = json.dumps(head, separators=(",", ":")).encode()
    return struct.pack("<I", len(h)) + h + cells.tobytes() + source.tobytes()


class Vapor:
    def __init__(self, publisher=None, load=None, get=aloft._get, decode=aloft.decode):
        self.publisher, self._load, self._get, self._decode = publisher, load or (goes._get if goes else None), get, decode
        self.grid = goes.Grid(GRID.north, GRID.west, GRID.step, GRID.ny, GRID.nx) if goes else None
        self.scans = {}             # "east", "west" -> (key, Fixed)
        self.model = None           # (run, forecast hour, mm on GRID)
        self.gz = None              # the newest map, gzipped
        self.built = None           # when it was made
        self.scan = None            # when its newest satellite scan started, None when it's the model alone
        self.valid = None           # the model hour in it, None when it's the satellites alone
        self._now = None            # (mm, source), for at()

    def _satellites(self, now):
        """Downloads each satellite's newest scan, and returns those recent enough to use. One that fails doesn't stop the other."""
        for side, bucket in goes.SATELLITES.items():
            try:
                key = goes.latest(bucket, PRODUCT, now, self._load)
                if self.scans.get(side, ("",))[0] != key:
                    data = self._load(f"https://{bucket}.s3.amazonaws.com/{key}")
                    with BUILD:
                        self.scans[side] = key, decode_tpw(data)
            except Exception as e:
                logging.info("vapor: GOES-%s: %s: %s", side.title(), type(e).__name__, e)
        return [f for _, f in self.scans.values() if abs((now - f.time).total_seconds()) <= SCAN_MAX_S]

    def _gfs(self, now):
        """The model's field for the hour nearest now, or the one already here while it's close enough, or None."""
        try:
            for run, fh in runs(now):
                if self.model and self.model[:2] == (run, fh):
                    break
                try:
                    rng = wanted(self._get(aloft.url(run, fh) + ".idx", timeout=30).decode())
                except urllib.error.HTTPError as e:
                    if e.code in (403, 404):
                        continue        # this run isn't out yet
                    raise
                if rng:
                    self.model = run, fh, refine(self._decode(self._get(aloft.url(run, fh), rng)))
                    break
        except Exception as e:
            logging.info("vapor: GFS: %s: %s", type(e).__name__, e)
        if self.model and abs((now - self.model[0]).total_seconds() / 3600 - self.model[1]) * 3600 <= MODEL_MAX_S:
            return self.model
        return None

    def build(self, now=None):
        """Downloads what's new and makes the map. False, with no map left, if neither source has anything recent."""
        now = now or datetime.now(timezone.utc)
        views = self._satellites(now) if goes else []
        model = self._gfs(now) if aloft.eccodes is not None or self._decode is not aloft.decode else None
        if not views and model is None:
            self.gz = self._now = self.scan = self.valid = None
            return False
        with BUILD:
            sat = goes.merge(views, "pw", self.grid) if views else None
            pw, source = combine(sat, model and model[2])
            self.scan = max(f.time for f in views) if views else None
            self.valid = model[0] + timedelta(hours=model[1]) if model else None
            self.gz = gzip.compress(pack(pw, source, now, self.scan, self.valid, model and model[0]), 6)
            self._now = pw, source
        self.built = now
        if self.publisher:
            self.publisher.map(NAME, self.gz)
        return True

    def at(self, lat, lon, temp_f=None):
        """The vapor above an already rounded point, for the point report, or None: the map's own cell, so it has one source."""
        have = self._now
        if have is None:
            return None
        j, i = round((GRID.north - lat) / GRID.step), round((lon - GRID.west) / GRID.step)
        if not (0 <= j < GRID.ny and 0 <= i < GRID.nx) or math.isnan(have[0][j, i]):
            return None
        mm, source = float(have[0][j, i]), int(have[1][j, i])
        return {"pw_mm": round(mm, 1), "pw_in": round(mm / MM_PER_IN, 2), "source": SOURCES[source],
                "zenith_wet_delay_m": round(wet_delay_m(mm, None if temp_f is None else (temp_f - 32) / 1.8), 3),
                "time": _stamp(self.scan if source == SATELLITE else self.valid)}

    def run(self):
        fails = 0
        while True:
            try:
                ok = self.build()
            except Exception as e:
                ok = False
                logging.info("vapor: %s: %s", type(e).__name__, e)
            fails = 0 if ok else fails + 1
            if fails in (1, 10):
                logging.warning("vapor: no recent satellite scan or model hour")
            time.sleep(EVERY_S if ok else RETRY_S)

    def start(self):
        if goes is None and aloft.eccodes is None:
            logging.warning("vapor: off, because neither h5py nor eccodes is installed (pip install -r requirements.txt)")
            return None
        threading.Thread(target=self.run, daemon=True).start()
        return self


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    v, t = Vapor(), time.time()
    if not v.build():
        raise SystemExit("neither the satellites nor the model answered")
    pw, source = v._now
    print(f"{len(v.gz) / 1e3:.0f} KB in {time.time() - t:.1f} s: {(source == SATELLITE).mean():.0%} from satellites (scan {_stamp(v.scan)}), "
          f"the rest from the model (valid {_stamp(v.valid)}); {np.nanmin(pw):.1f} to {np.nanmax(pw):.1f} mm, median {np.nanmedian(pw):.1f}")
    if v.model and v.scan:
        d = (pw - v.model[2])[source == SATELLITE]
        print(f"satellite minus model where both answer: {np.nanmean(d):+.1f} mm on average, {np.nanmedian(np.abs(d)):.1f} mm typical")
