#!/usr/bin/env python3
"""
The weather at one point, read off every MSCLO product at once: /v2/weather/{lat}/{lon} (feed_server.py).

Nothing is downloaded for a request. The newest pictures this server already has are sampled where the point is:

  surface    maps.py: temperature, feels-like and dew point at the ground's real elevation, humidity, pressure, wind,
             the HUG. Visibility is the nearest station's newest report (clouds.py), as in the visibility map
  sky        cloud3d.py: cloud layers above the ground at the point, from satellites and airport reports. The ceiling is
             the nearest station's when there's one close by
  radar      storms.py: the strongest echo at each height straight up from the point
  aloft      aloft.py: wind and temperature at seven heights, from the GFS model
  rainfall   rainfall.py: rain and melted snow over the last 24 hours, from radar corrected with gauges
  vapor      vapor.py: the water vapor overhead, from GOES satellites where it's clear and the GFS model elsewhere
  forecast   forecast.py: the next two days at the ground, every 3 hours, from the GFS model. The rest is all now

Everything here is an estimate between places that were measured, and can be wrong: every answer says so in "notice".
"category" repeats the values in every unit, by category and height (units.py).
A part that isn't ready is left out and named in "missing" (and in "loading" when it's on its way), so the rest still
answers. Heights are in feet, both above sea level ("_msl") and above the ground at the point ("_agl"). Winds are where
the wind comes from, in degrees true, and knots.

The point is rounded to 0.1 degree before it gets here, like every location. The ground's height is the average over
that 0.1 degree cell, so on a mountainside it can be well off the height of the exact spot.
"""
from __future__ import annotations
import gzip, json, math, struct, time

import numpy as np

import area, maps, units

KM_FT = 3280.84
STATION_MAX_NM = maps.GAP_KM / 1.852    # the nearest station's report is used out to here, as in the visibility map
ISA_FT, ISA_POWER, ISA_INHG = 145442.16, 0.190263, 29.92126       # the standard atmosphere up to 36,000 ft
PRECIP_DBZ = 20                         # weaker echoes are mostly drizzle that dries up, insects or clutter
LOW_FT = 5000                           # rain or snow at the ground is judged by the strongest echo this far up: far from a
                                        # radar its beam passes over the lowest heights, which then look empty
CEILING_MAX_NM = 30                     # the ceiling is the nearest station's out to here: satellites can't see cloud bases
CEILOMETER_FT = 12000                   # automated stations see cloud bases up to here
TOP_DBZ = 18                            # the usual threshold for how high a storm reaches
CLOUD_MIN = 0.06                        # less cloud than this counts as clear
# How much of the sky a layer covers -> the word airports use for it
COVERS = [(0.31, "FEW"), (0.56, "SCT"), (0.94, "BKN"), (9.0, "OVC")]
COVER_WORDS = {"FEW": "a few clouds", "SCT": "scattered clouds", "BKN": "mostly cloudy", "OVC": "overcast"}
COMPASS = ["north", "northeast", "east", "southeast", "south", "southwest", "west", "northwest"]


# ---- reading a grid at a point

def bilinear(a, north, west, step, lat, lon):
    """The value of a (..., ny, nx) grid at a point, between its four nearest cells; cells with no data (NaN) are left
    out of the average. NaN outside the grid or where all four are blank."""
    y, x = round((north - lat) / step, 6), round((lon - west) / step, 6)
    ny, nx = a.shape[-2:]
    lead = np.full(a.shape[:-2], np.nan)
    if not (-0.5 <= y <= ny - 0.5 and -0.5 <= x <= nx - 0.5):
        return lead
    y, x = min(max(y, 0), ny - 1), min(max(x, 0), nx - 1)
    j, i = int(y), int(x)
    total, weight = np.zeros(a.shape[:-2]), np.zeros(a.shape[:-2])
    for jj, wy in ((j, 1 - (y - j)), (j + 1, y - j)):
        for ii, wx in ((i, 1 - (x - i)), (i + 1, x - i)):
            if wy * wx > 0:
                v = a[..., jj, ii]
                ok = np.isfinite(v)
                total += np.where(ok, v, 0) * wy * wx
                weight += ok * wy * wx
    return np.where(weight > 0, total / np.where(weight > 0, weight, 1), lead)


class Decoded:
    """The gzipped maps, unpacked once each and again only when they change."""

    def __init__(self):
        self._have = {}

    def get(self, name, gz):
        """(header, (planes, nz, ny, nx) values with NaN for no data)."""
        have = self._have.get(name)
        if have is None or have[0] is not gz:
            body = gzip.decompress(gz)
            n = struct.unpack("<I", body[:4])[0]
            h = json.loads(body[4:4 + n])
            raw = np.frombuffer(body, np.uint8, offset=4 + n).reshape(len(h["planes"]), h["nz"], h["ny"], h["nx"])
            off, scale = (np.broadcast_to(np.array(h[k], np.float32), (len(raw),)).reshape(-1, 1, 1, 1) for k in ("offset", "scale"))
            v = (raw.astype(np.float32) - off) * scale
            v[raw == h["no_data"]] = np.nan
            have = self._have[name] = (gz, h, v)
        return have[1], have[2]


_decoded = Decoded()


def wind(u, v):
    """{"dir", "kt"} from the east and north components; no direction when it's calm."""
    kt = math.hypot(u, v)
    out = {"kt": round(kt)}
    if out["kt"] > 0:
        out["dir"] = round(math.degrees(math.atan2(-u, -v))) % 360 or 360
    return out


def _dist_nm(lat, lon, lat2, lon2):
    return math.hypot(lat2 - lat, (lon2 - lon) * math.cos(math.radians(lat))) * 60


# ---- the parts

def ground_ft(lat, lon, m):
    if m is None or getattr(m, "elev", None) is None:
        return None
    g = maps.FINE
    v = float(bilinear(m.elev, g.north, g.west, g.step, lat, lon))
    return None if math.isnan(v) else round(v * KM_FT)


def station(lat, lon, clouds, now):
    """The nearest station with a visibility report, or None."""
    best = None
    for o in list(clouds.surface) if clouds is not None else []:
        if o.get("vis_mi") is None or not o.get("id") or now - o["t"] > 100 * 60:
            continue
        d = _dist_nm(lat, lon, o["lat"], o["lon"])
        if d <= STATION_MAX_NM and (best is None or d < best[0]):
            best = d, o
    return best


def pressure_altitude(ft, altimeter_inhg):
    """Feet in the standard atmosphere where the pressure is the one at `ft` with this altimeter setting."""
    return ISA_FT - (ISA_FT - ft) * (altimeter_inhg / ISA_INHG) ** ISA_POWER


def density_altitude(pressure_ft, temp_c, dew_c=None):
    """Feet in the standard atmosphere where the air is as thin as it is here, below 36,000 ft. Dry air, as E6Bs and aircraft
    manuals have it, or with a dew point, counting the humidity too (damp air is lighter)."""
    p = (1 - pressure_ft / ISA_FT) ** (1 / ISA_POWER)                            # of the standard sea-level pressure
    vapor = 0 if dew_c is None else 6.112 * math.exp(17.67 * dew_c / (dew_c + 243.5)) / (p * ISA_INHG * maps.MB_PER_INHG)
    density = p * 288.15 / (temp_c + 273.15) * (1 - 0.378 * vapor)
    return ISA_FT * (1 - density ** (ISA_POWER / (1 - ISA_POWER)))


def surface(lat, lon, m, clouds, now, ground=None):
    out, when = {}, None
    gz = dict(m.gz) if m is not None else {}

    def at(name):
        nonlocal when
        if name not in gz:
            return None
        h, v = _decoded.get(name, gz[name])
        if name in ("feel", "hug"):         # categories: the cell itself, never an average
            j, i = round((h["north"] - lat) / h["step"]), round((lon - h["west"]) / h["step"])
            x = v[:, 0, j, i] if 0 <= j < h["ny"] and 0 <= i < h["nx"] else np.full(len(v), np.nan)
        else:
            x = bilinear(v[:, 0], h["north"], h["west"], h["step"], lat, lon)
        when = h["time"]
        return None if np.isnan(x).any() else (h, [float(c) for c in x])

    for key, names in (("temp_f", ("temp-elevation", "temp")), ("feels_like_f", ("feels-like",)), ("dew_point_f", ("dew-point",)),
                       ("humidity_pct", ("humidity",))):
        got = next((g for g in map(at, names) if g), None)
        if got:
            out[key] = round(got[1][0])
    got = at("pressure")
    if got:
        out["pressure_mb"] = round(got[1][0], 1)
        out["altimeter_inhg"] = round(got[1][0] / maps.MB_PER_INHG, 2)
        if ground is not None:
            high = pressure_altitude(ground, out["altimeter_inhg"])
            out["pressure_altitude_ft"] = int(round(high, -1))
            if "temp_f" in out:
                c = [(out[k] - 32) / 1.8 for k in ("temp_f", "dew_point_f") if k in out]
                out["density_altitude_dry_ft"] = int(round(density_altitude(high, c[0]), -1))
                if len(c) == 2:
                    out["density_altitude_ft"] = int(round(density_altitude(high, *c), -1))
    got = at("wind")
    if got:
        out["wind"] = wind(*got[1])
    got = at("feel")
    if got:
        out["feel"] = got[0]["categories"][int(got[1][0]) - 1]
    got = at("hug")
    if got:
        out["hug"] = int(got[1][0])
        out["hug_word"] = got[0]["words"][out["hug"] - 1]
    if out:
        out["time"] = when
    near = station(lat, lon, clouds, now)
    if near:
        d, o = near
        out["visibility_mi"] = round(min(o["vis_mi"], maps.VIS_MAX_MI), 2)
        out["visibility_from"] = {"id": o["id"], "nm": round(d, 1), "t": o["t"]}
        if o.get("wx"):
            out["visibility_from"]["wx"] = o["wx"]
    return out or None


def column(lat, lon, vol, motion=None, hours=0.0):
    """The cloud fraction (0..1, NaN = no data) at each height over a point, `hours` after the picture: each height is read
    where its cloud was then, back along the motion measured from the pictures (motion.py). None outside the grid."""
    from cloud3d import DZ, Z0
    g = vol.grid
    y, x = (g.north - lat) / g.step, (lon - g.west) / g.step
    if not (0 <= y <= g.ny - 1 and 0 <= x <= g.nx - 1):
        return None

    def read(k, y, x):
        j, i = min(int(y), g.ny - 2), min(int(x), g.nx - 2)
        cut = vol.cloud[k:k + 1, j:j + 2, i:i + 2].astype(np.float32)
        cut[cut == 255] = np.nan
        return float(bilinear(cut, g.north - j * g.step, g.west + i * g.step, g.step, g.north - y * g.step, g.west + x * g.step)[0]) / 100

    out = np.full(len(vol.cloud), np.nan)
    for k in range(len(out)):
        rate = motion.rate_at(g, lat, lon, Z0 + k * DZ) if motion is not None and hours > 0 else None
        if rate is not None:
            out[k] = read(k, min(max(y - rate[0] * hours, 0), g.ny - 1), min(max(x - rate[1] * hours, 0), g.nx - 1))
        if np.isnan(out[k]):
            out[k] = read(k, y, x)
    return out


def cover_ahead(lat, lon, vol, ground, motion, now):
    """A function: hours from now -> percent of the sky covered, carrying the clouds along their motion (NaN = unknown)."""
    from cloud3d import DZ, Z0
    age = max(now - vol.time.timestamp(), 0) / 3600
    above = Z0 + DZ * np.arange(len(vol.cloud)) + DZ / 2 > (ground or 0) / KM_FT

    def at(hours):
        f = column(lat, lon, vol, motion, age + hours)
        f = f[above & ~np.isnan(f)] if f is not None else np.empty(0)
        return float(f.max()) * 100 if len(f) else math.nan
    return at


def sky(lat, lon, vol, ground, clouds=None, motion=None, now=None):
    from cloud3d import DZ, Z0
    hours = max(now - vol.time.timestamp(), 0) / 3600 if now is not None and motion is not None and motion.dy is not None else 0.0
    f = column(lat, lon, vol, motion, hours)
    if f is None or np.isnan(f).all():
        return None
    gkm = (ground or 0) / KM_FT
    layers = []
    for k, c in enumerate(f):
        z = Z0 + k * DZ
        base, top = max(z - DZ / 2 if k else 0.0, gkm), z + DZ / 2
        if top <= gkm or not c >= CLOUD_MIN:
            continue
        cover = next(w for most, w in COVERS if c <= most)
        if layers and layers[-1]["cover"] == cover and abs(layers[-1]["_top"] - base) < 1e-6:
            layers[-1]["_top"] = top
            layers[-1]["pct"] = max(layers[-1]["pct"], round(float(c) * 100))
        else:
            layers.append({"cover": cover, "pct": round(float(c) * 100), "_base": base, "_top": top})
    out = {"cover_pct": max((l["pct"] for l in layers), default=0), "ceiling_ft_agl": None, "layers": layers, "time": vol.meta["time"], "carried_min": round(hours * 60)}
    for l in layers:
        b, t = l.pop("_base") * KM_FT, l.pop("_top") * KM_FT
        l["base_ft_msl"], l["top_ft_msl"] = round(b, -2), round(t, -2)
        l["base_ft_agl"], l["top_ft_agl"] = max(round(b - (ground or 0), -2), 0), round(t - (ground or 0), -2)
        for key in list(l):
            if key.endswith(("msl", "agl")):
                l[key] = int(l[key])
    ceilings = [l["base_ft_agl"] for l in layers if l["cover"] in ("BKN", "OVC")]
    near = min(((_dist_nm(lat, lon, r["lat"], r["lon"]), r["id"], r) for r in (clouds.near(lat, lon, CEILING_MAX_NM) if clouds is not None else [])),
               default=None)
    if near:
        said = [ft for c, ft in near[2]["layers"] if c in ("BKN", "OVC")]
        ceilings = [min(said)] if said else [ft for ft in ceilings if ft >= CEILOMETER_FT]      # it can't see higher ones
        out["ceiling_from"] = {"id": near[1], "nm": round(near[0], 1), "t": near[2]["t"], "layers": near[2]["layers"]}
    out["ceiling_ft_agl"] = min(ceilings, default=None)
    return out


def precip_kind(temp_f):
    return "rain" if temp_f is None or temp_f > 37 else "snow" if temp_f < 32 else "rain or snow"


def radar(lat, lon, scan, ground, temp_f=None):
    """The strongest echo at each height within the 0.1 degree cell the point was rounded to, or None where no radar reaches,
    since that isn't the same as no rain."""
    from storms import LEVELS
    if not scan.reaches(lat, lon):
        return None
    half = 0.05
    j0, j1 = (round((scan.north - lat + s * half) / scan.step) for s in (-1, 1))
    i0, i1 = (round((lon - scan.west + s * half) / scan.step) for s in (-1, 1))
    j0, i0, j1, i1 = max(j0, 0), max(i0, 0), min(j1 + 1, scan.shape[0]), min(i1 + 1, scan.shape[1])
    if j1 <= j0 or i1 <= i0:
        return None
    gft = ground or 0
    profile = []
    for km, tiles in zip(LEVELS, scan.levels):
        msl = km * KM_FT
        if msl >= gft:
            profile.append({"ft_agl": int(round(msl - gft, -2)), "ft_msl": int(round(msl, -2)), "dbz": int(scan._crop(tiles, j0, j1, i0, i1).max())})
    if not profile:
        return None
    low = max(p["dbz"] for p in profile if p is profile[0] or p["ft_agl"] <= LOW_FT)
    top = [p for p in profile if p["dbz"] >= TOP_DBZ]
    out = {"dbz": low, "max_dbz": max(p["dbz"] for p in profile), "precip": "none",
           "echo_top_ft_msl": top[-1]["ft_msl"] if top else None, "profile": profile, "time": scan.time.strftime("%Y-%m-%dT%H:%M:%SZ")}
    if low >= PRECIP_DBZ:
        out["precip"] = ("light " if low < 30 else "moderate " if low < 40 else "heavy ") + precip_kind(temp_f)
    elif out["max_dbz"] >= PRECIP_DBZ:
        out["precip"] = "aloft"
    return out


def winds(lat, lon, gz, ground):
    h, v = _decoded.get("winds-aloft", gz)
    at = bilinear(v, h["north"], h["west"], h["step"], lat, lon)        # (u, v, temp) x levels
    levels = []
    for k, ft in enumerate(h["levels_ft"]):
        if ft > (ground or 0) and np.isfinite(at[:, k]).all():
            levels.append({"ft_msl": ft, "ft_agl": int(round(ft - (ground or 0), -2)), "mb": h["levels_mb"][k], **wind(at[0, k], at[1, k]), "temp_c": round(float(at[2, k]))})
    return {"levels": levels, "time": h["time"], "run": h["run"]} if levels else None


def summary(doc):
    """The report in a few plain sentences."""
    s, k, r = doc.get("surface") or {}, doc.get("sky"), doc.get("radar")
    out = []
    if "temp_f" in s:
        t = f"{s['temp_f']} °F"
        if abs(s.get("feels_like_f", s["temp_f"]) - s["temp_f"]) >= 3:
            t += f", feels like {s['feels_like_f']}"
        out.append(t)
    if r and r["precip"] not in ("none", "aloft"):
        out.append(r["precip"].capitalize())
    elif r and r["precip"] == "aloft":
        out.append("Rain or snow overhead that isn't reaching the ground")
    if k:
        most = max(k["layers"], key=lambda l: l["pct"], default=None)
        t = COVER_WORDS[most["cover"]].capitalize() if most else "Clear" if k["ceiling_ft_agl"] is None else "Cloudy"
        if k["ceiling_ft_agl"] is not None:
            t += f", ceiling about {k['ceiling_ft_agl']:,} ft" if k["ceiling_ft_agl"] >= 100 else ", cloud down to the ground"
        out.append(t)
    if "wind" in s:
        w = s["wind"]
        out.append(f"Wind from the {COMPASS[round(w['dir'] / 45) % 8]} at {w['kt']} kt" if w["kt"] else "Calm")
    if "visibility_mi" in s:
        v = s["visibility_mi"]
        out.append("Visibility 10 miles or more" if v >= 10 else f"Visibility {v:g} mile{'' if v == 1 else 's'}")
    return ". ".join(out) + "." if out else ""


def report(lat, lon, clouds=None, surface_maps=None, cloud3d=None, storms=None, aloft=None, forecast=None, rainfall=None, now=None, vapor=None):
    """The report for an already rounded point, or None outside the area covered (area.py)."""
    now = time.time() if now is None else now
    if not area.inside(lat, lon):
        return None
    ground = ground_ft(lat, lon, surface_maps)
    vol = cloud3d.current() if cloud3d is not None else None        # asking keeps their downloads going
    scan = storms.current() if storms is not None else None
    moving = getattr(cloud3d, "motion", None)
    parts, loading = {}, []
    parts["surface"] = surface(lat, lon, surface_maps, clouds, now, ground)
    parts["sky"] = sky(lat, lon, vol, ground, clouds, moving, now) if vol is not None else None
    parts["radar"] = radar(lat, lon, scan, ground, (parts["surface"] or {}).get("temp_f")) if scan is not None else None
    parts["aloft"] = winds(lat, lon, aloft.gz, ground) if aloft is not None and aloft.gz is not None else None
    parts["forecast"] = forecast.at(lat, lon, ground, now, cover_ahead(lat, lon, vol, ground, moving, now) if vol is not None and moving is not None and moving.dy is not None else None) if forecast is not None and forecast.steps else None
    parts["rainfall"] = rainfall.at(lat, lon) if rainfall is not None else None      # never "loading": a new hour can take many minutes
    parts["vapor"] = vapor.at(lat, lon, (parts["surface"] or {}).get("temp_f")) if vapor is not None else None
    if surface_maps is not None and not surface_maps.gz:
        loading.append("surface")
    if cloud3d is not None and vol is None and not cloud3d.error:
        loading.append("sky")
    if storms is not None and scan is None and not storms.error:
        loading.append("radar")
    if aloft is not None and aloft.gz is None:
        loading.append("aloft")
    if forecast is not None and not forecast.steps:
        loading.append("forecast")
    if vapor is not None and vapor.gz is None:
        loading.append("vapor")
    doc = {"lat": lat, "lon": lon, "elev_ft": ground, "now": int(now), "summary": "", "notice": maps.NOTICE,
           **{k: v for k, v in parts.items() if v is not None}, "missing": [k for k, v in parts.items() if v is None], "loading": loading,
           "attribution": "NOAA/NWS (METARs, MRMS radar, GOES-East/West, GFS)."}
    doc["summary"] = summary(doc)
    doc["category"] = units.categories(doc)
    return doc
