#!/usr/bin/env python3
"""
A national temperature map for the lower 48, from airport reports (METARs).

The airport reports are already downloaded every few minutes for the clouds (clouds.py), and each one carries the
temperature. Every 30 minutes this spreads those readings over a 0.2 degree grid (each cell is a weighted average of
the airports around it, the nearer the heavier), and publishes it as /v2/temps/us and, with object storage on, as
msclo/temps-us.bin.gz in the bucket.

Binary format, like the other national pictures: a little-endian uint32 header length, a JSON header, then one byte
per cell, row by row from the north-west corner:

  header: {"nx", "ny", "nz": 1, "north", "west", "step", "planes": ["temp_f"], "offset": 60, "no_data": 0,
           "time", "stations", "min_f", "max_f", "attribution"}
  cell:   0 = no airport close enough to say; otherwise the temperature in whole degrees F is the byte minus offset

This is a sketch of the surface temperature between airports, not a forecast or a measurement at any one place.
"""
from __future__ import annotations
import gzip, json, logging, struct, threading, time
from datetime import datetime, timezone

import numpy as np

NORTH, SOUTH, WEST, EAST, STEP = 50.0, 24.0, -125.0, -66.0, 0.2
EVERY_S = 1800              # a new map every 30 minutes (airports report about once an hour)
RETRY_S = 60
SOFT_KM = 25.0              # an airport's weight is 1 / (distance^2 + SOFT_KM^2) ...
REACH_KM = 200.0            # ... out to this far
GAP_KM = 160.0              # a cell farther than this from every airport has no temperature (open ocean, deep Mexico)
OFFSET, NO_DATA = 60, 0
ATTRIBUTION = "NOAA/NWS Aviation Weather Center METARs"


def grid_shape():
    return int(round((NORTH - SOUTH) / STEP)) + 1, int(round((EAST - WEST) / STEP)) + 1


def interpolate(temps):
    """temps: [(lat, lon, deg C), ...] -> (ny, nx) float32 degrees F, NaN where no airport is close enough."""
    ny, nx = grid_shape()
    out = np.full((ny, nx), np.nan, np.float32)
    if not temps:
        return out
    t = np.asarray(temps, np.float64)
    slat, slon, sf = t[:, 0], t[:, 1], t[:, 2] * 9 / 5 + 32
    lons = WEST + np.arange(nx) * STEP
    for j in range(ny):
        lat = NORTH - j * STEP
        kx = 111.2 * np.cos(np.radians(lat))
        near = np.abs(slat - lat) * 111.2 < REACH_KM          # only airports in this band of latitude can count
        if not near.any():
            continue
        dy = (slat[near] - lat) * 111.2
        dx = (slon[near][None, :] - lons[:, None]) * kx          # (nx, stations)
        d2 = dx * dx + dy[None, :] ** 2
        w = np.where(d2 <= REACH_KM ** 2, 1.0 / (d2 + SOFT_KM ** 2), 0.0)
        ws = w.sum(axis=1)
        row = np.where(ws > 0, (w * sf[near][None, :]).sum(axis=1) / np.where(ws > 0, ws, 1), np.nan)
        row[d2.min(axis=1) > GAP_KM ** 2] = np.nan
        out[j] = row
    return out


def pack(temp_f, when, stations):
    """The binary answer for a (ny, nx) grid of degrees F (NaN = no data)."""
    ny, nx = temp_f.shape
    ok = ~np.isnan(temp_f)
    cells = np.full(temp_f.shape, NO_DATA, np.uint8)
    cells[ok] = np.clip(np.rint(temp_f[ok]) + OFFSET, 1, 255).astype(np.uint8)
    head = {"nx": nx, "ny": ny, "nz": 1, "north": NORTH, "west": WEST, "step": STEP, "planes": ["temp_f"],
            "offset": OFFSET, "no_data": NO_DATA, "time": datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "stations": stations, "min_f": int(np.nanmin(temp_f)) if ok.any() else None,
            "max_f": int(np.nanmax(temp_f)) if ok.any() else None, "attribution": ATTRIBUTION}
    h = json.dumps(head, separators=(",", ":")).encode()
    return struct.pack("<I", len(h)) + h + cells.tobytes()


class Temps:
    def __init__(self, clouds, publisher=None):
        self.clouds, self.publisher = clouds, publisher
        self.us = None              # the newest map, gzipped
        self.built = 0.0

    def build(self):
        temps = list(self.clouds.temps) if self.clouds else []
        if len(temps) < 50:
            return False            # the airport reports haven't arrived yet
        body = pack(interpolate(temps), self.clouds.loaded or time.time(), len(temps))
        self.us, self.built = gzip.compress(body, 6), time.time()
        if self.publisher:
            self.publisher.temps(self.us)
        return True

    def run(self):
        fails = 0
        while True:
            try:
                ok = self.build()
                if ok and (fails or not self.built):
                    logging.info("temps: map from %d airports", len(self.clouds.temps))
                fails = 0 if ok else fails
            except Exception as e:
                ok, fails = False, fails + 1
                if fails in (1, 10):
                    logging.warning("temps: %s: %s", type(e).__name__, e)
            time.sleep(EVERY_S if ok else RETRY_S)

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
        return self
