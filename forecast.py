#!/usr/bin/env python3
"""
The next two days at the ground for the lower 48 and the 200 miles past its borders (area.py), from NOAA's GFS weather model, for the point report (point.py).

Each GFS run (every 6 hours, out about 4 hours after its start time) is read every 3 hours out to AHEAD_H hours past now:
temperature, wind and gusts, how much of the sky is cloudy, and the rain or snow falling. Like the winds aloft (aloft.py)
only those pieces of each file are downloaded, about 5 MB a step, so 85 MB a run.

The model's cells are 0.25 degree (about 25 km) and so is its ground: the temperature is moved from the model's ground
height to the point's with the standard change with height. Showers and storms are smaller than a cell: the model says
when they're likely around, not when one hits. Needs eccodes, like aloft.py.
"""
from __future__ import annotations
import logging, math, threading, time, urllib.error
from datetime import datetime, timedelta, timezone

import numpy as np

import aloft
from aloft import KT_PER_MS, NORTH, STEP, WEST
from maps import LAPSE_C_KM

AHEAD_H, EVERY_H = 48, 3
ATTRIBUTION = aloft.ATTRIBUTION
FIELDS = {("TMP", "2 m above ground"): "temp_c", ("UGRD", "10 m above ground"): "u", ("VGRD", "10 m above ground"): "v",
          ("GUST", "surface"): "gust", ("TCDC", "entire atmosphere"): "cloud"}
# How much the model's cloud cover counts, by hours ahead; the rest is today's clouds carried along their motion.
# Chosen on 6 December days and checked on 6 others (tools/score_clouds.py): the clouds alone win for the first hour.
MODEL_SHARE = ((0, 1, 3), (0.0, 0.0, 0.5))
NOWCAST_H = 3                           # past this, the model alone
WET_MM_H = 0.1                          # less than this, averaged over 3 hours and a cell, is called dry
MODERATE_MM_H, HEAVY_MM_H = 2.5, 7.6    # NWS rain intensities


def wanted(idx_text, fh):
    """{name: (first byte, last byte or None)} for a step's fields, from its .idx file. "rate" is the precipitation
    averaged since the last multiple of 6 hours; see steps()."""
    lines = [l.split(":") for l in idx_text.splitlines() if l.count(":") >= 5]
    out = {}
    for k, f in enumerate(lines):
        name = FIELDS.get((f[3], f[4])) if f[5] == f"{fh} hour fcst" else None
        if (f[3], f[4]) == ("PRATE", "surface") and f[5].endswith(f"-{fh} hour ave fcst"):
            name = "rate"
        if (f[3], f[4]) == ("HGT", "surface"):
            name = "ground"
        if name:
            out[name] = (int(f[1]), int(lines[k + 1][1]) - 1 if k + 1 < len(lines) else None)
    return out


def last_three_hours(rate, before, fh):
    """The precipitation rate over the 3 hours up to fh. The model averages from the last multiple of 6 hours, so at
    6, 12, 18 ... the average covers 6 hours, and the first 3 of them (the step before) have to come out."""
    return rate if fh % 6 else np.maximum(2 * rate - before, 0)


class Forecast:
    def __init__(self, get=aloft._get, decode=aloft.decode):
        self._get, self._decode = get, decode
        self.run_time = None
        self.steps = []             # [(when it's for, {"temp_c", "u", "v", "gust", "cloud", "mm_h": (ny, nx) float32})]
        self.ground = None          # the model's ground, m

    def load(self, run, now):
        """Downloads a run's steps from now to AHEAD_H ahead. HTTPError 404 (or 403) if it isn't all out yet."""
        first = max(math.ceil((now - run).total_seconds() / 3600 / EVERY_H) * EVERY_H, EVERY_H)
        hours = list(range(first, first + AHEAD_H + 1, EVERY_H))
        self._get(aloft.url(run, hours[-1]) + ".idx", timeout=30)       # the last step comes out last
        steps, before, ground = [], None, None
        for fh in ([first - EVERY_H] if first % 6 == 0 else []) + hours:
            u = aloft.url(run, fh)
            parts = wanted(self._get(u + ".idx", timeout=30).decode(), fh)
            names = ["rate"] + (list(FIELDS.values()) if fh >= first else []) + (["ground"] if fh == first else [])
            f = {n: self._decode(self._get(u, parts[n])).astype(np.float32) for n in names}
            if fh >= first:
                ground = f.pop("ground", ground)
                f["mm_h"] = last_three_hours(f["rate"], before, fh) * 3600
                f["temp_c"] -= 273.15
                for k in ("u", "v", "gust"):
                    f[k] *= KT_PER_MS
            before = f.pop("rate")
            if fh >= first:
                steps.append((run + timedelta(hours=fh), f))
        self.run_time, self.steps, self.ground = run, steps, ground

    def build(self, now=None):
        """Loads the newest run if there's a newer one. True if there's a forecast."""
        now = now or datetime.now(timezone.utc)
        for run, _ in aloft.runs(now):
            if self.run_time is not None and run <= self.run_time:
                break
            try:
                self.load(run, now)
            except urllib.error.HTTPError as e:
                if e.code in (403, 404):
                    continue
                raise
            logging.info("forecast: GFS %s run, %d steps", f"{run:%Y-%m-%d %H}Z", len(self.steps))
            break
        return bool(self.steps)

    def at(self, lat, lon, ground_ft=None, now=None, cover_ahead=None):
        """The forecast for a point: {"run", "hours": [...], "attribution"}, or None. cover_ahead: hours from now -> percent
        of the sky covered if the clouds there now keep moving (point.py), for the first hours."""
        from point import bilinear, precip_kind, wind         # point.py imports nothing from here
        now = time.time() if now is None else now
        run, steps, ground = self.run_time, self.steps, self.ground
        get = lambda a: float(bilinear(a, NORTH, WEST, STEP, lat, lon))
        up_km = (ground_ft / 3280.84 - get(ground) / 1000) if ground_ft is not None and ground is not None else 0
        hours = []
        for t, f in steps:
            if t.timestamp() < now or math.isnan(get(f["temp_c"])):
                continue
            temp_f = round((get(f["temp_c"]) + LAPSE_C_KM * up_km) * 9 / 5 + 32)
            mm = get(f["mm_h"])
            h = {"t": int(t.timestamp()), "temp_f": temp_f, "wind": wind(get(f["u"]), get(f["v"])), "gust_kt": round(get(f["gust"])),
                 "cover_pct": round(get(f["cloud"])), "precip": "none", "precip_in": round(mm * EVERY_H / 25.4, 2)}
            ahead = (t.timestamp() - now) / 3600
            seen = cover_ahead(ahead) if cover_ahead is not None and ahead <= NOWCAST_H else math.nan
            if not math.isnan(seen):
                share = float(np.interp(ahead, *MODEL_SHARE))
                h["cover_pct"] = round(share * get(f["cloud"]) + (1 - share) * seen)
            if mm >= WET_MM_H:
                h["precip"] = ("light " if mm < MODERATE_MM_H else "moderate " if mm < HEAVY_MM_H else "heavy ") + precip_kind(temp_f)
            hours.append(h)
        return {"run": f"{run:%Y-%m-%dT%H}Z", "every_h": EVERY_H, "hours": hours, "attribution": ATTRIBUTION} if hours else None

    def run(self):
        fails = 0
        while True:
            try:
                ok = self.build()
                fails = 0
            except Exception as e:
                ok, fails = False, fails + 1
                if fails in (1, 10):
                    logging.warning("forecast: %s: %s", type(e).__name__, e)
            time.sleep(aloft.EVERY_S if ok else aloft.RETRY_S)

    def start(self):
        if aloft.eccodes is None:
            return None             # aloft.py has already said so
        threading.Thread(target=self.run, daemon=True).start()
        return self
