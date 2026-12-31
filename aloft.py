#!/usr/bin/env python3
"""
Winds and temperatures aloft for the lower 48 and the 200 miles past its borders (area.py), from NOAA's GFS weather model.

The National Weather Service's winds-aloft tables were discontinued with the NAM model in 2026, so this reads the
GFS instead: NOAA publishes each run (every 6 hours, about 4 hours after its start time) to a public bucket on AWS.
Only the pieces needed are downloaded, by byte range from each file's index: wind and temperature at seven pressure
levels, about 10 MB a run. The forecast hour nearest now is used, and checked again every 30 minutes.

Served at /v2/maps/us/winds-aloft and, with object storage on, published as msclo/maps/winds-aloft.bin.gz. Binary
like the surface maps (maps.py): a uint32 header length, a JSON header, then for each plane nz levels of one byte
per cell, row by row from the north-west corner:

  header: {"nx", "ny", "nz", "north", "west", "step": 0.25, "planes": ["u", "v", "temp"], "levels_mb", "levels_ft",
           "units": {"u": "kt", "v": "kt", "temp": "C"}, "offset": [128, 128, 100], "scale": [2, 2, 1], "no_data": 0,
           "time" (when it's valid), "run", "attribution"}
  value = (byte - offset) * scale for that plane; u and v are the east and north components of the wind

Needs the eccodes package (pip install eccodes) to read GRIB2; without it, winds aloft are off.
"""
from __future__ import annotations
import gzip, json, logging, struct, threading, time, urllib.error, urllib.request
from datetime import datetime, timedelta, timezone

import numpy as np

from area import EAST, NORTH, SOUTH, WEST
from memory import BUILD

try:
    import eccodes
except Exception:           # not installed, or its library is missing
    eccodes = None

BASE = "https://noaa-gfs-bdp-pds.s3.amazonaws.com"
USER_AGENT = "arkturis-forecaster/1"
LEVELS_MB = (925, 850, 700, 500, 300, 250, 200)
STEP = 0.25
EVERY_S, RETRY_S = 1800, 300
KT_PER_MS = 1.943844
ATTRIBUTION = "NOAA/NCEP GFS (NOAA Open Data Dissemination on AWS)"


def pressure_ft(mb):
    """The height of a pressure level in the standard atmosphere, in feet (what an altimeter set to 29.92 reads)."""
    return int(round(145366.45 * (1 - (mb / 1013.25) ** 0.190284), -2))


def runs(now):
    """(run start, forecast hour) to try, newest first: the last few runs, each at the hour nearest now."""
    t = now.replace(minute=0, second=0, microsecond=0)
    t -= timedelta(hours=t.hour % 6)
    out = []
    for k in range(4):
        run = t - timedelta(hours=6 * k)
        fh = int(round((now - run).total_seconds() / 3600 / 3)) * 3
        out.append((run, min(max(fh, 0), 24)))
    return out


def url(run, fh):
    return f"{BASE}/gfs.{run:%Y%m%d}/{run:%H}/atmos/gfs.t{run:%H}z.pgrb2.0p25.f{fh:03d}"


def _get(u, rng=None, timeout=60):
    req = urllib.request.Request(u, headers={"User-Agent": USER_AGENT})
    if rng:
        req.add_header("Range", f"bytes={rng[0]}-{rng[1]}")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def wanted(idx_text):
    """{(var, mb): (first byte, last byte or None)} for the fields we need, from a .idx file."""
    lines = [l.split(":") for l in idx_text.splitlines() if l.count(":") >= 5]
    out = {}
    for k, f in enumerate(lines):
        var, lev = f[3], f[4]
        if var in ("UGRD", "VGRD", "TMP") and lev.endswith(" mb") and lev[:-3].isdigit() and int(lev[:-3]) in LEVELS_MB:
            end = int(lines[k + 1][1]) - 1 if k + 1 < len(lines) else None
            out[(var, int(lev[:-3]))] = (int(f[1]), end)
    return out


def decode(msg):
    """A GFS 0.25 degree GRIB2 field cropped to the area covered (area.py): (ny, nx) float, north row first."""
    with BUILD:
        return _decode(msg)


def _decode(msg):
    h = eccodes.codes_new_from_message(msg)
    try:
        ni, nj = eccodes.codes_get(h, "Ni"), eccodes.codes_get(h, "Nj")
        lat0, lon0 = eccodes.codes_get(h, "latitudeOfFirstGridPointInDegrees"), eccodes.codes_get(h, "longitudeOfFirstGridPointInDegrees")
        d = eccodes.codes_get_values(h).reshape(nj, ni)
    finally:
        eccodes.codes_release(h)
    step = 360 / ni
    j0, j1 = int(round((lat0 - NORTH) / step)), int(round((lat0 - SOUTH) / step))      # rows run north to south
    i0, i1 = int(round(((WEST % 360) - lon0) / step)), int(round(((EAST % 360) - lon0) / step))
    return d[j0:j1 + 1, i0:i1 + 1].copy()        # not a view, which would keep the whole world's 8 MB


def pack(fields, valid, run):
    """fields: {(var, mb): (ny, nx)} -> the binary answer."""
    ny, nx = next(iter(fields.values())).shape
    planes = [("u", "UGRD", 128, 2, KT_PER_MS, 0), ("v", "VGRD", 128, 2, KT_PER_MS, 0), ("temp", "TMP", 100, 1, 1, -273.15)]
    body = b""
    for _, var, off, sc, mul, add in planes:
        for mb in LEVELS_MB:
            v = fields[(var, mb)] * mul + add
            cells = np.clip(np.rint(v / sc + off), 1, 255).astype(np.uint8)
            cells[np.isnan(v)] = 0
            body += cells.tobytes()
    head = {"nx": nx, "ny": ny, "nz": len(LEVELS_MB), "north": NORTH, "west": WEST, "step": STEP,
            "planes": [p[0] for p in planes], "levels_mb": list(LEVELS_MB), "levels_ft": [pressure_ft(mb) for mb in LEVELS_MB],
            "units": {"u": "kt", "v": "kt", "temp": "C"}, "offset": [p[2] for p in planes], "scale": [p[3] for p in planes],
            "no_data": 0, "time": f"{valid:%Y-%m-%dT%H:%M:%SZ}", "run": f"{run:%Y-%m-%dT%H}Z", "attribution": ATTRIBUTION}
    h = json.dumps(head, separators=(",", ":")).encode()
    return struct.pack("<I", len(h)) + h + body


class Aloft:
    def __init__(self, publisher=None):
        self.publisher = publisher
        self.gz = None              # the newest map, gzipped
        self.have = None            # (run, forecast hour) of it

    def build(self, now=None):
        """Downloads and publishes the newest run's hour nearest now. True if there's a map (new or already had)."""
        now = now or datetime.now(timezone.utc)
        for run, fh in runs(now):
            if self.have == (run, fh):
                return True
            try:
                idx = _get(url(run, fh) + ".idx", timeout=30).decode()
            except urllib.error.HTTPError as e:
                if e.code in (403, 404):
                    continue        # this run isn't out yet
                raise
            parts = wanted(idx)
            if len(parts) < 3 * len(LEVELS_MB):
                continue
            fields = {k: decode(_get(url(run, fh), rng)) for k, rng in parts.items()}
            valid = run + timedelta(hours=fh)
            self.gz = gzip.compress(pack(fields, valid, run), 6)
            self.have = (run, fh)
            if self.publisher:
                self.publisher.map("winds-aloft", self.gz)
            logging.info("aloft: GFS %s run, +%d h (valid %s)", f"{run:%Y-%m-%d %H}Z", fh, f"{valid:%H}Z")
            return True
        return self.gz is not None

    def run(self):
        fails = 0
        while True:
            try:
                ok = self.build()
                fails = 0
            except Exception as e:
                ok, fails = False, fails + 1
                if fails in (1, 10):
                    logging.warning("aloft: %s: %s", type(e).__name__, e)
            time.sleep(EVERY_S if ok else RETRY_S)

    def start(self):
        if eccodes is None:
            logging.warning("aloft: off, because eccodes isn't installed (pip install -r requirements.txt)")
            return None
        threading.Thread(target=self.run, daemon=True).start()
        return self
