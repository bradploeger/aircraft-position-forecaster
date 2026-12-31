#!/usr/bin/env python3
"""
National surface maps for the lower 48 and the 200 miles past its borders (area.py), from airport reports (METARs).

The airport reports are already downloaded every few minutes for the clouds (clouds.py). Every 30 minutes this turns
them into maps, served at /v2/maps/us/{name} and, with object storage on, published as msclo/maps/{name}.bin.gz:

  temp            air temperature, spread between airports (0.2 degree cells)
  temp-elevation  air temperature at the ground's real elevation (0.1 degree cells): see below
  feels-like      temp-elevation with wind chill when it's cold and heat index when it's hot (0.1 degree)
  dew-point       dew point at the ground's real elevation (0.1 degree)
  humidity        relative humidity at the ground's real elevation, in percent (0.1 degree)
  feel            what it feels like in words: the category numbers in the header's "categories" (0.1 degree)
  hug             the HUG: the weather overall, 1 (dreadful) to 13 (perfect), with words for each in "words" (0.1 degree)
  pressure        sea-level pressure from the altimeter settings, in millibars (0.2 degree)
  wind            surface wind, east and north components in knots (0.2 degree)
  visibility      how far you can see at the ground, in statute miles, 10 meaning 10 or more (0.1 degree): the nearest
                  station's newest report, not a blend, since fog and showers are too patchy to average

Spreading: each cell is a weighted average of the airports within REACH_KM, the nearer the heavier. A cell farther
than GAP_KM from every airport is left blank (open ocean, parts of northern Mexico).

Temperature at elevation: airports sit in valleys and on plains, so spreading their readings paints the mountains as
warm as the valleys. tempmodel.py works out how each spot differs from the airports around it. When it can't (it needs
the GFS model), around every spot the airports nearby are fitted to temperature = a + b * elevation,
weighted by distance, so b is the temperature change with height that the airports themselves measured there
(cooling with height normally, warming in a valley inversion). Where the nearby airports are all at about the same
height, b leans on the standard 6.5 C per km. The spot's temperature is then a + b * its average ground elevation
(data/elevation-0p1.bin.gz, from tools/build_elevation.py), plus the spread of what each airport differs from its own
fit, so the map still matches the airports where they are. Dew point gets the same treatment, for the heat index.

Binary format, like the other national pictures: a little-endian uint32 header length, a JSON header, then for each
plane one byte per cell, row by row from the north-west corner:

  header: {"nx", "ny", "nz": 1, "north", "west", "step", "planes": [...], "units", "offset", "scale", "no_data": 0,
           "time", "stations", "attribution", "notice"}
  value = (byte - offset) * scale; byte 0 = no data

These are sketches of the surface weather between airports, not forecasts or measurements at any one place.
"""
from __future__ import annotations
import gzip, json, logging, math, os, struct, threading, time
from dataclasses import dataclass
from datetime import datetime, timezone

import numpy as np

import area
from memory import BUILD

EVERY_S = 1800              # new maps every 30 minutes (airports report about once an hour)
RETRY_S = 60
SOFT_KM = 25.0              # an airport's weight in spreading is 1 / (distance^2 + SOFT_KM^2) ...
REACH_KM = 200.0            # ... out to this far
GAP_KM = 160.0              # a spot farther than this from every airport is blank
FIT_KM = 120.0              # the elevation fit weighs airports by exp(-(d / FIT_KM)^2), out to 2.5 times that
FIT_PRIOR_KM2 = 0.04        # how strongly the fit leans on the standard lapse rate (as if 200 m of spread in heights)
LAPSE_C_KM, LAPSE_LIMITS = -6.5, (-10.0, 8.0)       # temperature change with height: standard, and the most believed
DEW_LAPSE_C_KM, DEW_LIMITS = -2.0, (-8.0, 4.0)
MB_PER_INHG = 33.8639
VIS_MAX_MI = 10.0           # US stations report "10 miles or more" as 10
ATTRIBUTION = "NOAA/NWS Aviation Weather Center METARs"
NOTICE = ("Estimated conditions, extrapolated by a model from nearby data. May be incorrect. "
          "Not for real-world flight planning or safety decisions.")
ELEVATION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "elevation-0p1.bin.gz")


@dataclass(frozen=True)
class Grid:
    north: float
    south: float
    west: float
    east: float
    step: float

    @property
    def ny(self):
        return int(round((self.north - self.south) / self.step)) + 1

    @property
    def nx(self):
        return int(round((self.east - self.west) / self.step)) + 1

    def lats(self):
        return self.north - np.arange(self.ny) * self.step

    def lons(self):
        return self.west + np.arange(self.nx) * self.step


COARSE = Grid(area.NORTH, area.SOUTH, area.WEST, area.EAST, 0.2)
FINE = Grid(area.NORTH, area.SOUTH, area.WEST, area.EAST, 0.1)


def _d2(plat, plon, slat, slon):
    """Squared km from each point (rows) to each station (columns), flat-earth, fine at these distances."""
    kx = 111.2 * np.cos(np.radians(plat))[:, None]
    return ((slon[None, :] - plon[:, None]) * kx) ** 2 + ((slat[None, :] - plat[:, None]) * 111.2) ** 2


def _rows(grid, slat, band_km):
    """(row, lats, lons, which stations can matter) for each row of the grid."""
    lons = grid.lons()
    for j, lat in enumerate(grid.lats()):
        near = np.abs(slat - lat) * 111.2 < band_km
        yield j, np.full(lons.shape, lat), lons, near


def _spread(d2, v):
    w = np.where(d2 <= REACH_KM ** 2, 1.0 / (d2 + SOFT_KM ** 2), 0.0)
    ws = w.sum(axis=1)
    out = np.where(ws > 0, (w * v[None, :]).sum(axis=1) / np.where(ws > 0, ws, 1), np.nan)
    out[d2.min(axis=1, initial=np.inf) > GAP_KM ** 2] = np.nan
    return out


def spread(grid, slat, slon, v):
    """The stations' values v spread over the grid: (ny, nx), NaN where no station is close enough."""
    out = np.full((grid.ny, grid.nx), np.nan)
    for j, plat, plon, near in _rows(grid, slat, REACH_KM):
        if near.any():
            out[j] = _spread(_d2(plat, plon, slat[near], slon[near]), v[near])
    return out


def nearest(grid, slat, slon, v):
    """Each grid cell gets the value of the station nearest to it: (ny, nx), NaN farther than GAP_KM from every one."""
    out = np.full((grid.ny, grid.nx), np.nan)
    for j, plat, plon, near in _rows(grid, slat, GAP_KM):
        if near.any():
            d2 = _d2(plat, plon, slat[near], slon[near])
            k = d2.argmin(axis=1)
            out[j] = np.where(d2[np.arange(len(k)), k] <= GAP_KM ** 2, v[near][k], np.nan)
    return out


def _fit(d2, z, v, prior, limits):
    """Weighted fit v = a + b z around each point (z in km), leaning on b = prior where heights barely differ."""
    w = np.where(d2 <= (2.5 * FIT_KM) ** 2, np.exp(-d2 / FIT_KM ** 2), 0.0)
    sw = w.sum(axis=1)
    ok = sw > 1e-6
    sw1 = np.where(ok, sw, 1)
    mz, mv = (w * z).sum(axis=1) / sw1, (w * v).sum(axis=1) / sw1
    var = (w * z * z).sum(axis=1) / sw1 - mz ** 2
    cov = (w * z * v).sum(axis=1) / sw1 - mz * mv
    b = np.clip((cov + FIT_PRIOR_KM2 * prior) / (np.maximum(var, 0) + FIT_PRIOR_KM2), *limits)
    a = mv - b * mz
    return np.where(ok, a, np.nan), np.where(ok, b, prior)


FIT_ROWS = 100             # stations fitted at a time: 1000 took 150 MB


def at_elevation(grid, elev_km, slat, slon, sz, v, prior, limits):
    """v (measured at stations at heights sz km) at each grid cell's own height elev_km: (ny, nx), NaN where far."""
    # Each station's difference from its own neighbourhood's fit, so the map still matches the stations
    resid = np.empty(len(v))
    for k in range(0, len(v), FIT_ROWS):
        a, b = _fit(_d2(slat[k:k + FIT_ROWS], slon[k:k + FIT_ROWS], slat, slon), sz, v, prior, limits)
        resid[k:k + FIT_ROWS] = v[k:k + FIT_ROWS] - (a + b * sz[k:k + FIT_ROWS])
    out = np.full((grid.ny, grid.nx), np.nan)
    for j, plat, plon, near in _rows(grid, slat, 2.5 * FIT_KM):
        if not near.any():
            continue
        d2 = _d2(plat, plon, slat[near], slon[near])
        a, b = _fit(d2, sz[near], v[near], prior, limits)
        row = a + b * elev_km[j] + np.nan_to_num(_spread(d2, resid[near]))
        row[d2.min(axis=1, initial=np.inf) > GAP_KM ** 2] = np.nan
        out[j] = row
    return out


def wind_chill_heat_index(t_f, rh, wind_mph):
    """What the air feels like, in F: wind chill at 50 F and below with wind of 3 mph or more, the heat index at 80 F
    and above (NWS formulas), and the temperature in between."""
    out = t_f.copy()
    v16 = np.power(np.maximum(wind_mph, 0), 0.16)
    cold = (t_f <= 50) & (wind_mph >= 3)
    out[cold] = (35.74 + 0.6215 * t_f + (0.4275 * t_f - 35.75) * v16)[cold]
    hi = 0.5 * (t_f + 61 + (t_f - 68) * 1.2 + rh * 0.094)
    roth = (-42.379 + 2.04901523 * t_f + 10.14333127 * rh - 0.22475541 * t_f * rh - 6.83783e-3 * t_f ** 2
            - 5.481717e-2 * rh ** 2 + 1.22874e-3 * t_f ** 2 * rh + 8.5282e-4 * t_f * rh ** 2 - 1.99e-6 * t_f ** 2 * rh ** 2)
    hi = np.where((hi + t_f) / 2 >= 80, roth, hi)
    hot = (t_f >= 80) & ~np.isnan(rh)
    out[hot] = np.maximum(hi, t_f)[hot]
    return out


# The feel map's categories, coldest to hottest. Cold: NWS wind chill frostbite times (10 minutes at -35 F, 30 at -18 F).
# Hot: NWS heat index levels (caution 80, extreme caution 90, danger 103, extreme danger 125). Muggy: dew point 65 F or more.
CATEGORIES = ["extreme cold", "dangerous cold", "very cold", "cold", "cool", "comfortable", "muggy",
              "hot: caution", "hot: extreme caution", "dangerous heat", "extreme heat"]


def feel(feels_f, dew_f):
    """Category numbers (1 = extreme cold ... 11 = extreme heat; NaN where feels_f is) for the feels-like temperature."""
    cat = np.select([feels_f <= -35, feels_f <= -18, feels_f <= 15, feels_f <= 40, feels_f <= 60,
                     (feels_f < 80) & (dew_f >= 65), feels_f < 80, feels_f < 90, feels_f < 103, feels_f < 125],
                    [1, 2, 3, 4, 5, 7, 6, 8, 9, 10], 11).astype(np.float64)
    cat[np.isnan(feels_f)] = np.nan
    return cat


# ---- the HUG: one number for the weather overall, 1 to 13, 13 being perfect
# Starts at 13 and loses points for what makes being outside worse; see hug_weather() and hug().
HUG_WORDS = ["dreadful", "dreadful", "miserable", "miserable", "nasty", "unpleasant", "meh", "fair", "decent",
             "nice", "lovely", "beautiful", "perfect"]
# Present weather (METAR codes) -> points lost; the worst one counts
WX_POINTS = [("TS", 5), ("FZRA", 5), ("FZDZ", 4), ("+SN", 5), ("BLSN", 4), ("PL", 4), ("GR", 5), ("GS", 3), ("+RA", 4),
             ("SN", 3), ("RA", 3), ("-SN", 2), ("SG", 2), ("-RA", 2), ("DZ", 1.5), ("UP", 2), ("SH", 2), ("FG", 1.5),
             ("SS", 3), ("DS", 3), ("FC", 6), ("SQ", 3), ("HZ", 0.5), ("FU", 1), ("BR", 0.5)]


def hug_weather(o):
    """Points a station's report loses for its weather, sky, visibility and gusts (not temperature or steady wind,
    which come from the maps)."""
    wx = (o.get("wx") or "").split()
    lose = max([p for w in wx for code, p in WX_POINTS if (w == code or (code in w and not code.startswith(("-", "+"))))
                and not (code in ("RA", "SN") and w.startswith("-"))] or [0])
    sky = o.get("sky")
    lose += {None: 0, 0: 0, 1: 0, 2: 0.2, 3: 0.6, 4: 1.2}[sky]
    vis = o.get("vis_mi")
    if vis is not None:
        lose += 2 if vis < 0.5 else 1.2 if vis < 1 else 0.6 if vis < 3 else 0.2 if vis < 5 else 0
    g = o.get("gust_kt")
    if g:
        lose += min(max(g - 22, 0) / 8, 2)
    return min(lose, 9)


def hug(feels_f, dew_f, wind_mph, weather):
    """The HUG, 1-13 (NaN where feels_f is). weather: hug_weather() spread over the grid."""
    cold, hot = np.maximum(65 - feels_f, 0), np.maximum(feels_f - 78, 0)
    temp = np.minimum(cold / 9 + (cold > 40) * (cold - 40) / 10, 10) + np.minimum(hot / 5 + (hot > 25) * (hot - 25) / 5, 10)
    muggy = np.clip((dew_f - 62) / 4, 0, 2.5)
    wind = np.clip((wind_mph - 12) / 7, 0, 3)
    score = 13 - temp - muggy - wind - np.nan_to_num(weather)
    out = np.clip(np.rint(score), 1, 13)
    out[np.isnan(feels_f)] = np.nan
    return out


def humidity(t_c, dew_c):
    """Relative humidity in percent (Magnus formula)."""
    dew_c = np.minimum(dew_c, t_c)
    return 100 * np.exp(17.625 * dew_c / (243.04 + dew_c)) / np.exp(17.625 * t_c / (243.04 + t_c))


def pack(grid, planes, units, offset, scale, when, stations):
    """planes: [(name, (ny, nx) values with NaN for no data), ...] -> the binary answer."""
    head = {"nx": grid.nx, "ny": grid.ny, "nz": 1, "north": grid.north, "west": grid.west, "step": grid.step,
            "planes": [n for n, _ in planes], "units": units, "offset": offset, "scale": scale, "no_data": 0,
            "time": datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "stations": stations, "attribution": ATTRIBUTION, "notice": NOTICE}
    body = b""
    for _, v in planes:
        ok = ~np.isnan(v)
        cells = np.zeros(v.shape, np.uint8)
        cells[ok] = np.clip(np.rint(v[ok] / scale + offset), 1, 255).astype(np.uint8)
        body += cells.tobytes()
    h = json.dumps(head, separators=(",", ":")).encode()
    return struct.pack("<I", len(h)) + h + body


def load_elevation(path=ELEVATION_FILE):
    """FINE grid ground elevation in km, or None if the file isn't there."""
    try:
        with gzip.open(path) as f:
            return np.frombuffer(f.read(), "<i2").reshape(FINE.ny, FINE.nx).astype(np.float64) / 1000
    except (OSError, ValueError):
        return None


def build(obs, when, elev_km=None, model=None):
    """{name: binary answer} for the surface readings obs (clouds.surface()). model: tempmodel.Model, for the temperature at
    elevation; without it (or while it has nothing), the fit between the airports alone."""
    def col(*keys):
        rows = [o for o in obs if all(o.get(k) is not None for k in keys)]
        return rows, np.array([o["lat"] for o in rows]), np.array([o["lon"] for o in rows])

    out = {}
    rows, la, lo = col("temp_c")
    if len(rows) >= 50:
        f = spread(COARSE, la, lo, np.array([o["temp_c"] for o in rows]) * 9 / 5 + 32)
        out["temp"] = pack(COARSE, [("temp", f)], "F", 60, 1, when, len(rows))
    rows, la, lo = col("altim_inhg")
    if len(rows) >= 50:
        mb = spread(COARSE, la, lo, np.array([o["altim_inhg"] for o in rows]) * MB_PER_INHG)
        out["pressure"] = pack(COARSE, [("pressure", mb)], "mb", -930, 1, when, len(rows))
    wrows = [o for o in obs if o.get("wind_kt") is not None and (o.get("wind_dir") is not None or o["wind_kt"] == 0)]
    wla, wlo = np.array([o["lat"] for o in wrows]), np.array([o["lon"] for o in wrows])
    spd = np.array([o["wind_kt"] for o in wrows])
    dirs = np.radians(np.array([o["wind_dir"] or 0 for o in wrows]))
    wu, wv = -spd * np.sin(dirs), -spd * np.cos(dirs)          # the direction is where the wind comes from
    if len(wrows) >= 50:
        out["wind"] = pack(COARSE, [("u", spread(COARSE, wla, wlo, wu)), ("v", spread(COARSE, wla, wlo, wv))], "kt", 128, 1, when, len(wrows))
    rows, la, lo = col("vis_mi")
    if len(rows) >= 50:
        vis = nearest(FINE, la, lo, np.minimum(np.array([o["vis_mi"] for o in rows]), VIS_MAX_MI))
        out["visibility"] = pack(FINE, [("visibility", vis)], "mi", 0, 0.05, when, len(rows))
    rows, la, lo = col("temp_c", "elev_m")
    if len(rows) >= 50 and elev_km is not None:
        sz = np.array([o["elev_m"] for o in rows]) / 1000
        t_c = model.map(obs, when) if model is not None else None
        if t_c is None:
            t_c = at_elevation(FINE, elev_km, la, lo, sz, np.array([o["temp_c"] for o in rows]), LAPSE_C_KM, LAPSE_LIMITS)
        t_f = t_c * 9 / 5 + 32
        out["temp-elevation"] = pack(FINE, [("temp", t_f)], "F", 60, 1, when, len(rows))
        drows, dla, dlo = col("dew_c", "elev_m")
        if len(drows) >= 50:
            dz = np.array([o["elev_m"] for o in drows]) / 1000
            dew = np.minimum(at_elevation(FINE, elev_km, dla, dlo, dz, np.array([o["dew_c"] for o in drows]), DEW_LAPSE_C_KM, DEW_LIMITS), t_c)
            dew_f, rh = dew * 9 / 5 + 32, humidity(t_c, dew)
            out["dew-point"] = pack(FINE, [("dew", dew_f)], "F", 60, 1, when, len(drows))
            out["humidity"] = pack(FINE, [("rh", rh)], "%", 0, 1, when, len(drows))
            if len(wrows) >= 50:
                mph = np.hypot(spread(FINE, wla, wlo, wu), spread(FINE, wla, wlo, wv)) * 1.15078
                feels = wind_chill_heat_index(t_f, rh, np.nan_to_num(mph))
                out["feels-like"] = pack(FINE, [("feels", feels)], "F", 60, 1, when, len(rows))
                body = pack(FINE, [("feel", feel(feels, dew_f))], "category", 0, 1, when, len(rows))
                n = struct.unpack("<I", body[:4])[0]
                head = json.loads(body[4:4 + n]); head["categories"] = CATEGORIES
                h = json.dumps(head, separators=(",", ":")).encode()
                out["feel"] = struct.pack("<I", len(h)) + h + body[4 + n:]
                hrows = [o for o in obs if o.get("temp_c") is not None]
                weather = spread(FINE, np.array([o["lat"] for o in hrows]), np.array([o["lon"] for o in hrows]),
                                 np.array([hug_weather(o) for o in hrows]))
                body = pack(FINE, [("hug", hug(feels, dew_f, mph, weather))], "HUG", 0, 1, when, len(hrows))
                n = struct.unpack("<I", body[:4])[0]
                head = json.loads(body[4:4 + n]); head["words"] = HUG_WORDS
                h = json.dumps(head, separators=(",", ":")).encode()
                out["hug"] = struct.pack("<I", len(h)) + h + body[4 + n:]
    return out


NAMES = ("temp", "temp-elevation", "feels-like", "dew-point", "humidity", "feel", "hug", "pressure", "wind", "visibility")


class Maps:
    def __init__(self, clouds, publisher=None, model=False):
        self.clouds, self.publisher = clouds, publisher
        self.gz = {}                # name -> the newest map, gzipped
        self.modelled = False       # did the newest temperature at elevation come from tempmodel.py?
        self.built = 0.0
        self.elev = load_elevation()
        if self.elev is None:
            logging.warning("maps: no %s, so no temp-elevation or feels-like maps (run tools/build_elevation.py)", ELEVATION_FILE)
        self.model = None           # tempmodel.Model, if it's on
        if model and self.elev is not None:
            try:
                import tempmodel
                if tempmodel.aloft.eccodes is not None:
                    self.model = tempmodel.Model(self.elev, FINE)
            except (OSError, ValueError, KeyError) as e:
                logging.warning("maps: no temperature model: %s", e)

    def build(self):
        obs = list(self.clouds.surface) if self.clouds else []
        if len(obs) < 50:
            return False            # the airport reports haven't arrived yet
        when = self.clouds.loaded or time.time()
        self.modelled = self.model is not None and self.model.gfs(when) is not None
        with BUILD:
            made = build(obs, when, self.elev, self.model)
        for name, body in made.items():
            gz = gzip.compress(body, 6)
            self.gz[name] = gz
            if self.publisher:
                self.publisher.map(name, gz)
        self.built = time.time()
        return bool(made)

    def _load_model(self):
        """Gets the GFS fields the temperature model needs for the next build. Without them, build() does without."""
        try:
            if self.model is not None and not self.model.load():
                logging.warning("maps: no GFS run for the temperature model yet")
        except Exception as e:
            logging.warning("maps: temperature model: %s: %s", type(e).__name__, e)

    def run(self):
        fails, first = 0, True
        while True:
            try:
                self._load_model()
                t0 = time.time()
                ok = self.build()
                if ok and (fails or first):
                    logging.info("maps: %s from %d airports in %.1f s", ", ".join(self.gz), len(self.clouds.surface), time.time() - t0)
                    first = False
                fails = 0 if ok else fails
            except Exception as e:
                ok, fails = False, fails + 1
                if fails in (1, 10):
                    logging.warning("maps: %s: %s", type(e).__name__, e)
            time.sleep(EVERY_S if ok else RETRY_S)

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
        return self
