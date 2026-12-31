#!/usr/bin/env python3
"""
Rain and melted snow over the last 24 hours for the lower 48: what radar saw, corrected with rain gauges.

Two maps, rebuilt every hour, served at /v2/maps/us/{name} and published like the others (maps.py):

  rain-24h         radar corrected with gauges: the one to use
  rain-24h-radar   radar alone, for comparison

Radar: 24 hourly totals from NOAA's MRMS radar mosaic, radar only (no gauges in them), averaged to 0.05 degree cells
(about 5 km) and added up here. Radar guesses the rain from echoes well above the ground, so it can be far off, most
of all behind mountains and far from a radar. False downpours that sit still beside a radar are taken out (add_up()).

Gauges: NOAA's MADIS hydrology feed, about 8,000 river, dam, fire-weather, flood-warning and highway gauges in the lower
48 whose networks share their readings with the National Weather Service. About 1,800 are USGS stations, 70% of the rain
gauges USGS had reporting there on 27 December 2026. Most report a counter that only goes up, so a gauge's 24 hours
is the counter now less the counter a day ago (day_totals()).

Correction, at every cell, from the gauges nearest to it (correct()):
  1. the radar total times how much the gauges around caught per inch the radar saw there, nearer gauges counting more;
  2. plus what each of the nearest gauges still differs from that, spread by distance, and more of it where it rained more.
So far from any gauge it's the radar as it was, and at a gauge it nearly matches the gauge.

Bad gauges (good_gauges()): some are clogged, stuck, or frozen, and read too little, a few read far too much. Each
is compared with what the radar and the other gauges say there, and left out when it's too far off. Snow is harder: most
gauges aren't heated, and only catch it when it melts, maybe days later. A gauge that caught nothing where radar saw
snow is left out, and where most of it fell as snow the answer goes only halfway to the gauges.

NOAA's climate reference stations (USCRN) are in the feed too. They're left out, to keep them as a fair test of the
result (tools/score_rain.py). The settings below were chosen on 4-14 December 2026 and on every Wednesday from 3 June to
26 August 2026, all but CLUTTER_*, which was added after 15-25 December had been scored. Score other days.

Everything is mm inside; the maps are in inches of water. The binary format is the one in maps.py, except that rain needs
fine steps when it's light and big ones when it's heavy: the header's "values" lists what each byte means.
"""
from __future__ import annotations
import gzip, io, json, logging, math, struct, threading, time, urllib.error, urllib.request, zlib
from datetime import datetime, timezone

import numpy as np

import area
import maps
from maps import Grid, NOTICE, _d2
from memory import BUILD

try:
    from PIL import Image
except ImportError:
    Image = None

MRMS = "https://noaa-mrms-pds.s3.amazonaws.com/CONUS"
MADIS = "https://madis-data.ncep.noaa.gov/madisPublic1/data/LDAD/hydro/netCDF"
USER_AGENT = "arkturis-forecaster/1"
ATTRIBUTION = "NOAA/NWS MRMS radar, and rain gauges from NOAA MADIS and the networks that share their data through it"
HOURS = 24
READY_S = 80 * 60            # an hour's gauge reports are nearly all in this long after it
CHECK_S = 600
STALE_H = 6                  # with no newer gauges than this, the maps are taken down rather than shown as the last 24 hours
MAX_BYTES = 60_000_000
MM_PER_IN = 25.4

GRID = Grid(area.NORTH - 0.025, area.SOUTH + 0.025, area.WEST + 0.025, area.EAST - 0.025, 0.05)     # cell centres; each is 5 x 5 of the mosaic's cells
CELL = 5
MOSAIC = (3500, 7000, 55.0, -130.0)                      # rows, columns, north and west edges
NO_RADAR = 65535                                         # in the packed hours: outside the radars' reach
SNOW_FLAG = 3                                            # in MRMS PrecipFlag
MIN_HOURS = 22                                           # of radar
MIN_GAUGES = 1000            # fewer than this and there's no corrected map

CLUTTER_TIMES, CLUTTER_MM, CLUTTER_HOURS = 4, 1.0, 8      # add_up()

RATIO_KM = 100.0             # step 1: gauges count by exp(-(distance / RATIO_KM)^2) ...
RATIO_PRIOR_MM = 100.0       # ... leaning on the radar being right, as if this much rain had shown it
RATIO_LIMITS = (0.2, 5.0)
RATIO_NEAREST = 30
SPREAD_KM = 5.0              # step 2: by 1 / (distance^2 + SPREAD_KM^2) ...
SPREAD_NEAREST = 12
SPREAD_PRIOR = 0.002         # ... leaning on no difference
SPREAD_MM = 2.0              # differences are taken relative to the square root of the rain there plus this
REACH_KM = 250.0
SNOW_SHARE = 0.3             # more of the total than this fell as snow: treated as snow
SNOW_TRUST = 0.5             # ... and the correction goes this far
OFF_LOW, OFF_HIGH, OFF_SNOW = (1.3, 0.3), (2.0, 0.4), (1.6, 0.6)     # good_gauges(): (at least, share), in square roots of mm


# ---- radar

def _get(url, timeout=60):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=timeout) as r:
        return r.read(MAX_BYTES)


def mosaic_url(product, hour):
    t = datetime.fromtimestamp(hour, timezone.utc)
    return f"{MRMS}/{product}_00.00/{t:%Y%m%d}/MRMS_{product}_00.00_{t:%Y%m%d-%H}0000.grib2.gz"


def mosaic_rows(data):
    """An MRMS file's values, some rows at a time so it never has to be in memory as numbers all at once: yields (first
    row, values), rows from north to south, negative where there's no radar."""
    b = gzip.decompress(data)
    p, scale, png = 16, None, None
    while b[p:p + 4] != b"7777":
        n, sec = struct.unpack(">IB", b[p:p + 5])
        if n < 5:
            raise ValueError("bad section")
        if sec == 3 and struct.unpack(">II", b[p + 30:p + 38]) != MOSAIC[1::-1]:
            raise ValueError("unexpected grid")
        if sec == 5:
            _, tmpl, ref, e, d, _ = struct.unpack(">IHfHHB", b[p + 5:p + 20])
            if tmpl != 41:
                raise ValueError("unexpected packing")
            sign = lambda v: -(v & 0x7FFF) if v & 0x8000 else v
            scale = ref, 2.0 ** sign(e), 10.0 ** -sign(d)
        elif sec == 7:
            png = b[p + 5:p + n]
        p += n
    img = Image.open(io.BytesIO(png))
    if img.size != MOSAIC[1::-1] or scale is None:
        raise ValueError("unexpected image")
    ref, two, ten = scale
    for j in range(0, MOSAIC[0], 250):
        yield j, (ref + np.asarray(img.crop((0, j, MOSAIC[1], j + 250))).astype(np.float32) * two) * ten


_J0, _I0 = round((MOSAIC[2] - GRID.north) / 0.05 - 0.5), round((GRID.west - MOSAIC[3]) / 0.05 - 0.5)


def _cells(v):
    return v.reshape(v.shape[0] // CELL, CELL, -1, CELL).mean(axis=(1, 3))[:, _I0:_I0 + GRID.nx]


def _pack_mm(mm, blank=None):
    v = np.clip(np.rint(mm * 50), 0, NO_RADAR - 1).astype(np.uint16)
    if blank is not None:
        v[blank] = NO_RADAR
    return zlib.compress(v.tobytes(), 1)


def _unpack_mm(z):
    """(mm, where there's no radar)."""
    v = np.frombuffer(zlib.decompress(z), np.uint16).reshape(GRID.ny, GRID.nx)
    out = v.astype(np.float32) / 50
    out[v == NO_RADAR] = 0
    return out, v == NO_RADAR


def _cells_of(data, *parts):
    """The averages over the grid's cells of each of the functions `parts` of an MRMS file's values."""
    out = [np.empty((MOSAIC[0] // CELL, GRID.nx), np.float32) for _ in parts]
    for j, v in mosaic_rows(data):
        for o, part in zip(out, parts):
            o[j // CELL:(j + len(v)) // CELL] = _cells(part(v))
    return [o[_J0:_J0 + GRID.ny] for o in out]


def radar_hour(rain, flag=None):
    """(rain, the part of it that fell as snow), both packed small, from an hour's RadarOnly_QPE_01H and PrecipFlag files.
    Without the flag file, no snow."""
    mm, none = _cells_of(rain, lambda v: np.maximum(v, 0), lambda v: (v < 0).astype(np.float32))
    snow = np.zeros_like(mm)
    if flag is not None:                                        # one file after the other: each unpacks to 50 MB
        snowy, falling = _cells_of(flag, lambda v: (np.rint(v) == SNOW_FLAG).astype(np.float32), lambda v: (v > 0.5).astype(np.float32))
        snow = mm * snowy / np.maximum(falling, 0.01)
    return _pack_mm(mm, none > 0.5), _pack_mm(snow)


def _around(mm):
    """What's usual around each cell: the most any of the nine half-degree squares around it has in its middle (median)."""
    n = 10
    square = np.median(mm.reshape(GRID.ny // n, n, GRID.nx // n, n).swapaxes(1, 2).reshape(GRID.ny // n, GRID.nx // n, n * n), axis=2)
    p = np.pad(square, 1, mode="edge")
    most = np.max([p[j:j + square.shape[0], i:i + square.shape[1]] for j in range(3) for i in range(3)], axis=0)
    return np.repeat(np.repeat(most, n, axis=0), n, axis=1)


def _wider(mask, by):
    p = np.pad(mask, by)
    return np.any([p[j:j + mask.shape[0], i:i + mask.shape[1]] for j in range(2 * by + 1) for i in range(2 * by + 1)], axis=0)


def add_up(hours):
    """(mm, the share of it that was snow) over the hours, NaN where radar was missing for more than a tenth of them.

    Storms move and clutter doesn't: a few radars paint a false downpour over the same hills or waves next to them for hours
    (12 inches at Langley Hill, Washington, on 27 December 2026, with under an inch in every gauge around). So a spot that
    has far more than its surroundings in CLUTTER_HOURS or more of the hours is brought down to what's usual around it."""
    total, tame, snow, seen = (np.zeros((GRID.ny, GRID.nx), np.float32) for _ in range(4))
    hot = np.zeros((GRID.ny, GRID.nx), np.uint8)
    for rain, s in hours:
        mm, blank = _unpack_mm(rain)
        usual = _around(mm)
        hot += mm > CLUTTER_TIMES * usual + CLUTTER_MM
        total += mm
        tame += np.minimum(mm, usual)
        seen += ~blank
        snow += _unpack_mm(s)[0]
    share = snow / np.maximum(total, 0.01)
    clutter = _wider(hot >= CLUTTER_HOURS, 2)
    total[clutter] = tame[clutter]
    total[seen < 0.9 * len(hours)] = np.nan
    return total, share


# ---- gauges

_NC = {1: "i1", 2: "S1", 3: ">i2", 4: ">i4", 5: ">f4", 6: ">f8"}


def netcdf_records(f, want, chunk=2000):
    """Yields {name: values} for `chunk` records at a time from a NetCDF classic file. The gauge files unpack to about 90 MB,
    nearly all of it columns nobody needs here, so they're read as they unpack."""
    def u():
        return struct.unpack(">i", f.read(4))[0]

    def name():
        n = u()
        s = f.read(n)
        f.read(-n % 4)
        return s.decode()

    def skip_attributes():
        u()
        for _ in range(u()):
            name()
            t, n = u(), u()
            size = n * np.dtype(_NC[t]).itemsize
            f.read(size + -size % 4)

    magic = f.read(4)
    if magic[:3] != b"CDF" or magic[3] not in (1, 2):
        raise ValueError("not a NetCDF classic file")
    left = u()
    u()
    dims = [(name(), u()) for _ in range(u())]
    skip_attributes()
    u()
    cols = []
    for _ in range(u()):
        n = name()
        d = [u() for _ in range(u())]
        skip_attributes()
        t, size = u(), u()
        at = u() if magic[3] == 1 else struct.unpack(">q", f.read(8))[0]
        if d and dims[d[0]][1] == 0:
            cols.append((n, _NC[t], tuple(dims[k][1] for k in d[1:]), size, at))
    start, size = min(c[4] for c in cols), sum(c[3] for c in cols)
    cols = [c for c in cols if c[0] in want]
    if len(cols) != len(want):
        raise ValueError("columns missing: " + ", ".join(sorted(set(want) - {c[0] for c in cols})))
    row = np.dtype({"names": [c[0] for c in cols], "formats": [(c[1], c[2]) for c in cols], "offsets": [c[4] - start for c in cols], "itemsize": size})
    f.seek(start)
    while left > 0:
        b = f.read(size * min(chunk, left))
        n = len(b) // size
        if not n:
            raise ValueError("the file is cut short")
        a = np.frombuffer(b, row, n)
        yield {c: np.array(a[c]) for c in want}
        left -= n


def _text(a):
    return np.ascontiguousarray(a).view(f"S{a.shape[1]}")[:, 0]


COLUMNS = ("stationId", "stationName", "dataProvider", "latitude", "longitude", "observationTime", "precipAccum", "precip1hr")
AFTER_S = 1500               # a reading this long after the hour still counts as the hour's


def gauge_hour(data, hour):
    """The gauges' readings on the hour: {"id", "lat", "lon", "count" (the running counter, mm), "hour" (the last hour's
    rain, mm)}, arrays with one entry per gauge, NaN for what it doesn't report. The first reading after the hour counts.
    Left out: CoCoRaHS (people, once a day) and USCRN, which are kept to check the result against."""
    parts = []
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as f:
        for c in netcdf_records(f, COLUMNS):
            late, lat, lon = c["observationTime"] - hour, c["latitude"], c["longitude"]
            ok = (late >= -60) & (late <= AFTER_S) & (lat > GRID.south) & (lat < GRID.north) & (lon > GRID.west) & (lon < GRID.east)
            ok &= (np.abs(c["precipAccum"]) < 1e6) | (np.abs(c["precip1hr"]) < 1e6)
            if ok.any():
                ok[ok] &= (_text(c["dataProvider"][ok]) != b"CoCoRaHS") & (np.char.find(_text(c["stationName"][ok]), b"CRN") < 0)
            parts.append((_text(c["stationId"][ok]), late[ok], *(c[k][ok].astype(np.float32) for k in ("latitude", "longitude", "precipAccum", "precip1hr"))))
    sid, late, lat, lon, count, last = (np.concatenate(p) for p in zip(*parts))
    ids, first = np.unique(sid, return_index=True)
    out = {"id": ids, "lat": lat[first], "lon": lon[first]}
    for name, v in (("count", count), ("hour", last)):
        k = np.nonzero(np.abs(v) < 1e6)[0]
        k = k[np.argsort(-late[k], kind="stable")]              # the earliest is written last, and stays
        out[name] = np.full(len(ids), np.nan, np.float32)
        out[name][np.searchsorted(ids, sid[k])] = v[k]
    return out


def day_totals(hours):
    """(lat, lon, mm) of every gauge with a believable 24 hours. hours: gauge_hour() for each hour from 24 hours ago to now,
    25 of them, None where one is missing.

    From the counter where there is one: it needs a reading at both ends and 6 in all, and one that ran backward (reset, or
    emptied) or jumped 150 mm between readings isn't believed. Otherwise the hourly amounts, with at most one missing."""
    have = [h for h in hours if h is not None]
    if not have:
        return np.empty(0), np.empty(0), np.empty(0)
    ids, where = np.unique(np.concatenate([h["id"] for h in have]), return_index=True)
    lat, lon = (np.concatenate([h[k] for h in have])[where].astype(np.float64) for k in ("lat", "lon"))
    count, hourly = (np.full((len(ids), HOURS + 1), np.nan) for _ in range(2))
    for n, h in enumerate(hours):
        if h is not None:
            k = np.searchsorted(ids, h["id"])
            count[k, n], hourly[k, n] = h["count"], h["hour"]
    seen = ~np.isnan(count)
    last = np.maximum.accumulate(np.where(seen, np.arange(HOURS + 1), 0), axis=1)
    step = np.diff(np.take_along_axis(count, last, axis=1), axis=1)          # gaps carry the last reading on
    ok = seen[:, 0] & seen[:, -1] & (seen.sum(axis=1) >= 6)
    step[~ok] = np.inf
    ok &= (step.min(axis=1) >= -3) & (step.max(axis=1) <= 150)
    mm = np.where(ok, np.maximum(count[:, -1] - count[:, 0], 0), np.nan)
    amounts = hourly[:, 1:]
    enough = (~np.isnan(amounts)).sum(axis=1) >= HOURS - 1
    mm = np.where(np.isnan(mm) & enough, np.nansum(amounts, axis=1), mm)
    k = (mm >= 0) & (mm < 600)
    return lat[k], lon[k], mm[k]


# ---- the correction

def _nearest(lat, lon, glat, glon, n, itself=None):
    """(squared km, index) of up to n gauges nearest to each point, nearest first, infinite where there are fewer within
    REACH_KM. The points should be close together: gauges far from all of them are never looked at. itself: the points are
    gauges, and each one's own reading (its index among them, or -1) is left out."""
    pad = REACH_KM / 111.2
    wide = pad / max(math.cos(math.radians(float(np.abs(lat).max()))), 0.1)
    g = np.nonzero((glat > lat.min() - pad) & (glat < lat.max() + pad) & (glon > lon.min() - wide) & (glon < lon.max() + wide))[0]
    near, which = np.full((len(lat), n), np.inf), np.zeros((len(lat), n), int)
    if not len(g):
        return near, which
    d2 = _d2(lat, lon, glat[g], glon[g])
    if itself is not None:
        d2[g[None, :] == itself[:, None]] = np.inf
    d2[d2 > REACH_KM ** 2] = np.inf
    k = np.argpartition(d2, n - 1, axis=1)[:, :n] if len(g) > n else np.tile(np.arange(len(g)), (len(lat), 1))
    d = np.take_along_axis(d2, k, axis=1)
    o = np.argsort(d, axis=1)
    m = k.shape[1]
    near[:, :m], which[:, :m] = np.take_along_axis(d, o, axis=1), g[np.take_along_axis(k, o, axis=1)]
    return near, which


def _ratio(d2, gauge, radar):
    w = np.exp(-d2 / RATIO_KM ** 2)
    return np.clip(((w * gauge).sum(axis=1) + RATIO_PRIOR_MM) / ((w * radar).sum(axis=1) + RATIO_PRIOR_MM), *RATIO_LIMITS)


def _blocks(lat, lon, deg):
    """The points in groups that are close together: arrays of indices."""
    key = np.floor(lat / deg).astype(int) * 1000 + np.floor((lon + 180) / deg).astype(int)
    order = np.argsort(key, kind="stable")
    return np.split(order, np.nonzero(np.diff(key[order]))[0] + 1) if len(order) else []


class Correction:
    """What a set of gauges says about the radar. lat, lon, gauge and radar (mm, the cell the gauge is in) are arrays."""

    def __init__(self, lat, lon, gauge, radar):
        self.lat, self.lon, self.gauge, self.radar = lat, lon, gauge, radar
        self.left = np.empty(len(lat))                          # what's left over after the ratio of the other gauges around
        for b in _blocks(lat, lon, 2.0):
            d2, k = _nearest(lat[b], lon[b], lat, lon, RATIO_NEAREST, itself=b)
            first = _ratio(d2, gauge[k], radar[k]) * radar[b]
            self.left[b] = (gauge[b] - first) / np.sqrt(first + SPREAD_MM)

    def at(self, lat, lon, radar, itself=None):
        """Corrected mm at points close together where radar has `radar` mm."""
        d2, k = _nearest(lat, lon, self.lat, self.lon, RATIO_NEAREST, itself)
        first = _ratio(d2, self.gauge[k], self.radar[k]) * radar
        w = 1 / (d2[:, :SPREAD_NEAREST] + SPREAD_KM ** 2)
        left = (w * self.left[k[:, :SPREAD_NEAREST]]).sum(axis=1) / (w.sum(axis=1) + SPREAD_PRIOR)
        return np.maximum(first + np.sqrt(first + SPREAD_MM) * left, 0)


def good_gauges(lat, lon, gauge, radar, snow, rounds=3):
    """Which gauges to believe: those near enough to what the radar and the other believed gauges say there. Gauges fail
    low far more often than high, so low is judged more strictly, except in snow, where they all read low."""
    snowy = snow > SNOW_SHARE
    frozen = snowy & (gauge < 0.3) & (radar > 1)
    ok = ~frozen
    for _ in range(rounds):
        idx = np.nonzero(ok)[0]
        if len(idx) <= RATIO_NEAREST:
            break
        c = Correction(lat[ok], lon[ok], gauge[ok], radar[ok])
        place = np.full(len(lat), -1)
        place[idx] = np.arange(len(idx))
        want = np.empty(len(lat))
        for b in _blocks(lat, lon, 2.0):
            want[b] = c.at(lat[b], lon[b], radar[b], itself=place[b])
        root = np.sqrt(want)
        off = np.sqrt(gauge) - root
        limit = lambda least_share: np.maximum(least_share[0], least_share[1] * root)
        ok = np.where(snowy, np.abs(off) <= limit(OFF_SNOW), (off >= -limit(OFF_LOW)) & (off <= limit(OFF_HIGH))) & ~frozen
    return ok


def cell_of(lat, lon):
    """(row, column) of the grid cell each point is in."""
    return (np.clip(np.rint((GRID.north - lat) / GRID.step), 0, GRID.ny - 1).astype(int),
            np.clip(np.rint((lon - GRID.west) / GRID.step), 0, GRID.nx - 1).astype(int))


def correct(total, snow, lat, lon, gauge):
    """(corrected mm on the grid, gauges used, gauges left out). total, snow: add_up(). The rest: day_totals()."""
    j, i = cell_of(lat, lon)
    radar = total[j, i].astype(np.float64)
    k = np.isfinite(radar)
    lat, lon, gauge, radar, share = lat[k], lon[k], gauge[k], radar[k], snow[j, i][k]
    ok = good_gauges(lat, lon, gauge, radar, share)
    c = Correction(lat[ok], lon[ok], gauge[ok], radar[ok])
    out = np.full(total.shape, np.nan, np.float32)
    glat, glon = GRID.lats(), GRID.lons()
    side = 20                                                   # cells: 1 degree
    for j in range(0, GRID.ny, side):
        for i in range(0, GRID.nx, side):
            box = np.s_[j:j + side, i:i + side]
            r, s = total[box], snow[box]
            see = np.isfinite(r)
            if not see.any():
                continue
            la, lo = np.meshgrid(glat[j:j + side], glon[i:i + side], indexing="ij")
            mm = c.at(la[see], lo[see], r[see].astype(np.float64))
            part = out[box]
            part[see] = np.where(s[see] > SNOW_SHARE, SNOW_TRUST * mm + (1 - SNOW_TRUST) * r[see], mm)
    return out, int(ok.sum()), int((~ok).sum())


# ---- the maps

# Byte -> inches: 0 is no data, 1 is none, then steps of 0.01 inch growing to about 0.6 inch at the top, 39 inches
VALUES = [None] + [round(0.606 * (math.exp(0.0165 * k) - 1), 3) for k in range(255)]
_STEPS = np.array(VALUES[1:])


def pack(mm, when, gauges=0, dropped=0, hours=HOURS):
    """mm on the grid -> the binary answer, in inches."""
    ok = ~np.isnan(mm)
    cells = np.zeros(mm.shape, np.uint8)
    cells[ok] = np.searchsorted((_STEPS[1:] + _STEPS[:-1]) / 2, mm[ok] / MM_PER_IN) + 1
    stamp = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    head = {"nx": GRID.nx, "ny": GRID.ny, "nz": 1, "north": GRID.north, "west": GRID.west, "step": GRID.step, "planes": ["rain"],
            "units": "in", "no_data": 0, "values": VALUES, "from": stamp(when - HOURS * 3600), "time": stamp(when), "radar_hours": hours,
            "stations": gauges, "stations_left_out": dropped, "attribution": ATTRIBUTION, "notice": NOTICE}
    h = json.dumps(head, separators=(",", ":")).encode()
    return struct.pack("<I", len(h)) + h + cells.tobytes()


NAMES = ("rain-24h", "rain-24h-radar")


class Rainfall:
    def __init__(self, publisher=None, get=_get):
        self.publisher, self._get = publisher, get
        self.radar, self.gauges = {}, {}            # the hour it ends (seconds since 1970) -> radar_hour(), gauge_hour()
        self.gz = {}
        self.when, self.built = None, 0.0           # the hour the maps end, and when they were made
        self.used = self.dropped = 0
        self._mm = None                             # (corrected, radar, snow share), for at()

    def _fetch(self, have, hour, load):
        """Adds an hour, unless it isn't out yet. True if it's new."""
        if hour in have:
            return False
        try:
            have[hour] = load(hour)
            return True
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                return False
            raise

    def _radar(self, hour):
        rain = self._get(mosaic_url("RadarOnly_QPE_01H", hour))
        try:
            flag = self._get(mosaic_url("PrecipFlag", hour))
        except urllib.error.HTTPError:
            flag = None
        with BUILD:
            return radar_hour(rain, flag)

    def _gauges(self, hour):
        return gauge_hour(self._get(f"{MADIS}/{datetime.fromtimestamp(hour, timezone.utc):%Y%m%d_%H}00.gz"), hour)

    def build(self, now=None):
        """Downloads what's missing and makes the maps if there's a newer hour. True if they're up to date."""
        now = time.time() if now is None else now
        end = int((now - READY_S) // 3600) * 3600
        if self.when == end:
            return True
        span = [end - k * 3600 for k in range(HOURS, -1, -1)]
        for have in (self.radar, self.gauges):
            for h in [h for h in have if h < span[0]]:
                del have[h]
        for h in reversed(span):
            self._fetch(self.gauges, h, self._gauges)
            if h != span[0]:
                self._fetch(self.radar, h, self._radar)
        if self.when is not None and now - self.when > STALE_H * 3600:
            self.gz, self._mm = {}, None
        # An hour can be missing, so end on the newest one that has both kinds of data, and gauges a day before it too
        hours = [self.radar[h] for h in span[1:] if h in self.radar]
        if end not in self.gauges or len(hours) < MIN_HOURS:
            return False
        lat, lon, mm = day_totals([self.gauges.get(h) for h in span])
        if len(mm) < MIN_GAUGES:
            return False
        with BUILD:
            total, snow = add_up(hours)
            fixed, self.used, self.dropped = correct(total, snow, lat, lon, mm)
            self._mm = tuple(a.astype(np.float16) for a in (fixed, total, snow))
            for name, v, n in (("rain-24h", fixed, (self.used, self.dropped)), ("rain-24h-radar", total, (0, 0))):
                self.gz[name] = gzip.compress(pack(v, end, *n, hours=len(hours)), 6)
        if self.publisher:
            for name in self.gz:
                self.publisher.map(name, self.gz[name])
        self.when, self.built = end, time.time()
        return True

    def at(self, lat, lon):
        """The last 24 hours at a point, for the point report: {"rain_24h_in", "radar_24h_in", "mostly_snow", "from",
        "time"}, or None. Inches of water, melted if it was snow."""
        if self._mm is None or not (GRID.south <= lat <= GRID.north and GRID.west <= lon <= GRID.east):
            return None
        from point import bilinear
        fixed, total, snow = self._mm
        v, r = (float(bilinear(a, GRID.north, GRID.west, GRID.step, lat, lon)) for a in (fixed, total))
        if math.isnan(v):
            return None
        j, i = cell_of(np.array(lat), np.array(lon))
        return {"rain_24h_in": round(v / MM_PER_IN, 2), "radar_24h_in": round(r / MM_PER_IN, 2),
                "mostly_snow": bool(v >= 0.25 and snow[j, i] > 0.5), "from": self.when - HOURS * 3600, "time": self.when}

    def run(self):
        fails = 0
        while True:
            try:
                t, before = time.time(), self.when
                ok = self.build()
                if ok and self.when != before and (before is None or fails):
                    logging.info("rainfall: 24 hours to %s from radar and %d gauges (%d left out) in %.0f s",
                                 datetime.fromtimestamp(self.when, timezone.utc).strftime("%H:%MZ"), self.used, self.dropped, time.time() - t)
                fails = 0 if ok else fails + 1
                if fails in (1, 36):
                    logging.warning("rainfall: gauges or radar not in yet")
            except Exception as e:
                fails += 1
                if fails in (1, 36):
                    logging.warning("rainfall: %s: %s", type(e).__name__, e)
            time.sleep(CHECK_S)

    def start(self):
        if Image is None:
            logging.warning("rainfall: off, because Pillow isn't installed (pip install -r requirements.txt)")
            return None
        threading.Thread(target=self.run, daemon=True).start()
        return self


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    r, t = Rainfall(), time.time()
    if not r.build():
        raise SystemExit(f"not enough data: {len(r.radar)} hours of radar, {len(r.gauges)} of gauges")
    print(f"24 hours to {datetime.fromtimestamp(r.when, timezone.utc):%Y-%m-%d %H:%M}Z: {r.used} gauges, {r.dropped} left out, in {time.time() - t:.0f} s")
    for name, gz in r.gz.items():
        print(f"{name}: {len(gz) / 1e3:.0f} KB")
