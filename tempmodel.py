#!/usr/bin/env python3
"""
Our own model of how temperature changes with the ground, for the temperature-at-elevation map (maps.py).

Airports sit in valleys and on plains. To say how warm it is on the slope above them, a fixed rate (3.6 F per 1,000 ft)
is wrong much of the time: on a dry afternoon it's steeper, and on a clear, calm morning the valley is often the
coldest place around. This works the difference out for each spot and moment:

  temperature = what the airports nearby read, on average (near ones and ones at a similar height count most)
              + a sum of COLUMNS, each times its weight from data/temperature-model.json

The columns are how much higher the spot is than those airports, times the humidity, time of day, season, wind and
cloud; how far it stands above or below the land around it (cold air pools in valleys); and how much warmer or colder
NOAA's GFS model has the air there than over the airports. The airports set the level; the columns only say how the
spot differs from them.

tools/fit_temperature.py chose the weights, from airports and climate stations over 2026, and scored them on days and
stations it hadn't used. See the README for how it did.

The GFS part is ten fields, read for the two forecast steps around now, about 8 MB a step. Without it (or without
eccodes) maps.py goes back to the fit between the airports alone. Everything is worked out a row at a time to stay small.
"""
from __future__ import annotations
import json, logging, math, os, urllib.error
from datetime import datetime, timedelta, timezone

import numpy as np

import aloft

FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "temperature-model.json")
REACH_KM, GAP_KM = 200.0, 160.0     # airports are used out to here; a spot farther than GAP_KM from all of them has no answer
SOFT_KM, KM_PER_KM = 15.0, 100.0    # weight 1 / (distance^2 + SOFT_KM^2 + (KM_PER_KM * height difference)^2)
LEVELS_MB = (1000, 925, 850, 700)
STEP_H = 3
MAX_AGE_S = 12 * 3600               # a model run older than this isn't used (they come every 6 hours, 4 hours late)
KT = 1.943844
COLUMNS = ("up", "gfs ground", "gfs air", "up x gfs rate", "above 0.2", "above 0.5",
           "above 0.2 x day", "above 0.2 x night", "above 0.2 x cloudy night", "above 0.2 x windy night", "above 0.2 x afternoon",
           "above 0.5 x day", "above 0.5 x night", "above 0.5 x cloudy night", "above 0.5 x windy night", "above 0.5 x afternoon",
           "up x dryness x day", "up x dryness x night", "up x windy night", "up x cloudy night", "up x dryness x afternoon",
           "up x cloudy day", "up x windy day", "up x dryness", "up x dew point", "up x day", "up x night", "up x afternoon", "up x winter")


def sun(lat, lon, when):
    """(sine of the sun's height, sine of the hour angle: -1 at 6 in the morning, 1 at 6 in the evening), sun time."""
    t = datetime.fromtimestamp(when, timezone.utc)
    tilt = math.radians(-23.44 * math.cos(2 * math.pi * (t.timetuple().tm_yday + 10) / 365))
    hour = np.radians(15 * (t.hour + t.minute / 60 + lon / 15 - 12))
    lat = np.radians(lat)
    return np.sin(lat) * math.sin(tilt) + np.cos(lat) * math.cos(tilt) * np.cos(hour), np.sin(hour)


def read(a, north, west, step, lat, lon):
    """Grid a (rows from the north) at each lat, lon, blended between the four cells around it, held at the edges."""
    y, x = np.clip((north - lat) / step, 0, a.shape[0] - 1), np.clip((lon - west) / step, 0, a.shape[1] - 1)
    j, i = np.minimum(y.astype(int), a.shape[0] - 2), np.minimum(x.astype(int), a.shape[1] - 2)
    fy, fx = y - j, x - i
    return (a[j, i] * (1 - fy) + a[j + 1, i] * fy) * (1 - fx) + (a[j, i + 1] * (1 - fy) + a[j + 1, i + 1] * fy) * fx


def box_mean(a, half):
    """Each cell's average over the square reaching `half` cells either side (the edge cells are repeated past the edge)."""
    n = 2 * half + 1
    s = np.pad(a, half, mode="edge").cumsum(0).cumsum(1)
    s = np.pad(s, ((1, 0), (1, 0)))
    return (s[n:, n:] - s[:-n, n:] - s[n:, :-n] + s[:-n, :-n]) / n ** 2


class Land:
    """The ground's height and how it lies in the land around it, from the elevation grid (km, maps.FINE)."""

    def __init__(self, elev_km, grid):
        self.at = grid.north, grid.west, grid.step
        self.near, self.wide = box_mean(elev_km, 2), box_mean(elev_km, 5)       # 0.2 and 0.5 degree either side

    def above(self, lat, lon, z):
        """How far a height stands above the average ground 0.2 and 0.5 degree around it, km."""
        return z - read(self.near, *self.at, lat, lon), z - read(self.wide, *self.at, lat, lon)


def air(gfs, lat, lon, z):
    """The model's temperature (C) in the free air at height z (km), and the ground's height and temperature there."""
    g = lambda k: read(gfs[k], aloft.NORTH, aloft.WEST, aloft.STEP, lat, lon)
    zs, ts = [g(f"z{mb}") / 1000 for mb in LEVELS_MB], [g(f"t{mb}") - 273.15 for mb in LEVELS_MB]

    def at(h):
        out = ts[0] - 6.5 * (h - zs[0])                         # under the lowest level: the standard change
        for k in range(len(zs) - 1):
            up = h >= zs[k]
            out = np.where(up, ts[k] + (h - zs[k]) / (zs[k + 1] - zs[k]) * (ts[k + 1] - ts[k]), out)
        return out
    return at, g("ground") / 1000, g("t2") - 273.15


class Airports:
    """The airport reports, with everything about them that doesn't depend on the spot. Arrays: lat, lon, z (km),
    temp and dew (C), wind (kt), sky (0 clear .. 4 overcast); dew, wind and sky may have NaN."""

    def __init__(self, lat, lon, z, temp, dew, wind, sky, land, gfs):
        self.lat, self.lon, self.z, self.temp = lat, lon, z, temp
        self.near, self.wide = land.above(lat, lon, z)
        at, ground, t2 = air(gfs, lat, lon, z)
        self.gfs_ground, self.gfs_air = t2 - 6.5 * (z - ground), at(z)
        self.dry, self.dew, self.wind, self.sky = temp - dew, dew, wind, sky


def columns(lat, lon, z, s: Airports, land, gfs, when, skip=None):
    """(the airports' weighted average temperature, (spots, len(COLUMNS)) array) at spots lat, lon, height z (km).
    NaN average where no airport is close enough. skip: (spots, airports) bool, airports a spot mustn't use (testing)."""
    near = np.abs(s.lat - lat.min()) * 111.2 < REACH_KM + 111.2 * np.ptp(lat)
    kx = 111.2 * np.cos(np.radians(lat))[:, None]
    d2 = ((s.lon[near] - lon[:, None]) * kx) ** 2 + ((s.lat[near] - lat[:, None]) * 111.2) ** 2
    if skip is not None:
        d2[skip[:, near]] = np.inf
    w = np.where(d2 <= REACH_KM ** 2, 1 / (d2 + SOFT_KM ** 2 + (KM_PER_KM * (z[:, None] - s.z[near])) ** 2), 0)
    total = w.sum(axis=1)
    ok = (total > 0) & (d2.min(axis=1, initial=np.inf) < GAP_KM ** 2)
    w /= np.where(total > 0, total, 1)[:, None]

    def mean(v, missing=None):
        v = v[near]
        if missing is None:
            return w @ v
        has = np.isfinite(v)
        n = w @ has
        return np.where(n > 1e-9, w @ np.where(has, v, 0) / np.where(n > 1e-9, n, 1), missing)

    up = z - mean(s.z)
    dry, dew = np.clip(mean(s.dry, 8), 0, 40) / 10, mean(s.dew, 5) / 10
    wind, sky = np.clip(mean(s.wind, 6) / KT, 0, 15) / 5, mean(s.sky, 1.5) / 4
    high, late = sun(lat, lon, when)
    day, night = np.maximum(high, 0), np.maximum(-high, 0)
    winter = math.cos(2 * math.pi * (datetime.fromtimestamp(when, timezone.utc).timetuple().tm_yday - 15) / 365)
    at, ground, t2 = air(gfs, lat, lon, z)
    start = np.minimum(z - up, z)
    rate = (at(start + 0.6) - at(start)) / 0.6                  # the model's change with height over the 2,000 ft above the airports
    cols = [up, t2 - 6.5 * (z - ground) - mean(s.gfs_ground), at(z) - mean(s.gfs_air), up * rate]
    above = [a - mean(b) for a, b in zip(land.above(lat, lon, z), (s.near, s.wide))]
    cols += above
    for a in above:
        cols += [a * day, a * night, a * night * sky, a * night * wind, a * late]
    cols += [up * dry * day, up * dry * night, up * wind * night, up * sky * night, up * dry * late, up * sky * day, up * wind * day,
             up * dry, up * dew, up * day, up * night, up * late, up * winter]
    return np.where(ok, mean(s.temp), np.nan), np.stack(cols, axis=1)


def wanted(idx_text, fh):
    """{name: (first byte, last byte or None)} for the fields used, from a GFS step's .idx file."""
    names = {("TMP", "2 m above ground"): "t2", ("HGT", "surface"): "ground"}
    names.update({(v, f"{mb} mb"): f"{k}{mb}" for v, k in (("TMP", "t"), ("HGT", "z")) for mb in LEVELS_MB})
    lines = [l.split(":") for l in idx_text.splitlines() if l.count(":") >= 5]
    out = {}
    for k, f in enumerate(lines):
        name = names.get((f[3], f[4]))
        if name and f[5] == (f"{fh} hour fcst" if fh else "anl"):
            out[name] = (int(f[1]), int(lines[k + 1][1]) - 1 if k + 1 < len(lines) else None)
    return out


class Model:
    def __init__(self, elev_km, grid, path=FILE, get=aloft._get, decode=aloft.decode):
        with open(path) as f:
            doc = json.load(f)
        if tuple(doc["columns"]) != COLUMNS:
            raise ValueError(f"{path} was made for other columns; run tools/fit_temperature.py")
        self.weights = np.array(doc["weights"])
        self.elev, self.grid, self.land = elev_km, grid, Land(elev_km, grid)
        self._get, self._decode = get, decode
        self.steps = {}             # when it's for -> {name: (ny, nx) float32}: the steps just before and after now
        self.run_time = None

    # ---- the GFS

    def load(self, now=None):
        """Reads the two steps around now from the newest run that has them, if they aren't in yet. True if they are."""
        now = now or datetime.now(timezone.utc)
        first = now.replace(hour=now.hour // STEP_H * STEP_H, minute=0, second=0, microsecond=0)
        need = [first, first + timedelta(hours=STEP_H)]
        for run, _ in aloft.runs(now):
            if self.run_time == run and all(t in self.steps for t in need):
                return True
            keep = self.steps if self.run_time == run else {}
            try:
                got = {t: keep.get(t) or self._step(run, int((t - run).total_seconds() // 3600)) for t in need}
            except urllib.error.HTTPError as e:
                if e.code in (403, 404):
                    continue        # this run isn't out yet
                raise
            if self.run_time != run:
                logging.info("temperature model: GFS %s run", f"{run:%Y-%m-%d %H}Z")
            self.steps, self.run_time = got, run
            return True
        return False

    def _step(self, run, fh):
        u = aloft.url(run, fh)
        parts = wanted(self._get(u + ".idx", timeout=30).decode(), fh)
        if len(parts) < 2 + 2 * len(LEVELS_MB):
            raise ValueError("fields missing from the GFS index")
        return {k: self._decode(self._get(u, rng)).astype(np.float32) for k, rng in parts.items()}

    def gfs(self, when):
        """The model's fields at a time (seconds since 1970), between the two steps around it, or None."""
        steps, run = self.steps, self.run_time
        if len(steps) < 2 or when - run.timestamp() > MAX_AGE_S:
            return None
        (a, fa), (b, fb) = sorted(steps.items())
        f = (when - a.timestamp()) / (b - a).total_seconds()
        if not -0.2 <= f <= 1.2:
            return None
        return {k: fa[k] + np.float32(f) * (fb[k] - fa[k]) for k in fa}

    # ---- the map

    def predict(self, lat, lon, z, airports, gfs, when):
        base, cols = columns(lat, lon, z, airports, self.land, gfs, when)
        return base + cols @ self.weights

    def map(self, obs, when):
        """Temperature (C) at every grid cell's own height, from clouds.surface() readings, or None without the GFS."""
        gfs = self.gfs(when)
        rows = [o for o in obs if o.get("temp_c") is not None and o.get("elev_m") is not None]
        if gfs is None or len(rows) < 50:
            return None
        col = lambda k: np.array([np.nan if o.get(k) is None else o[k] for o in rows], float)
        s = Airports(col("lat"), col("lon"), col("elev_m") / 1000, col("temp_c"), col("dew_c"), col("wind_kt"), col("sky"), self.land, gfs)
        lons = self.grid.lons()
        return np.stack([self.predict(np.full(len(lons), lat), lons, self.elev[j], s, gfs, when).astype(np.float32) for j, lat in enumerate(self.grid.lats())])
