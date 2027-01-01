"""
The point report's values by category, each in every unit the weather page offers, milli-electronvolts and Beaufort included:
the "category" part of /v2/weather/{lat}/{lon} (point.py). It's worked out from the report's other fields, which stay as they
are, so both always say the same thing.

Under each category, "surface" is at the ground, "alt" is a list of heights going up, and "forecast" is a list of times.
"""
from __future__ import annotations

import maps

K_MEV = 0.08617333                      # Boltzmann's constant in meV per kelvin: a temperature as the energy kT
BEAUFORT = [0, 1, 4, 7, 11, 17, 22, 28, 34, 41, 48, 56, 64]         # force n starts at this many knots
HEIGHTS = ("ft_msl", "ft_agl")


def temp(f):
    k = (f - 32) / 1.8 + 273.15
    return {"F": round(f, 1), "C": round(k - 273.15, 1), "K": round(k, 2), "meV": round(k * K_MEV, 2)}


def speed(kt):
    return {"kt": kt, "mph": round(kt * 1.15078, 1), "kph": round(kt * 1.852, 1), "bft": max(n for n, least in enumerate(BEAUFORT) if kt >= least - 0.5)}


def wind(w):
    return {**({"dir": w["dir"]} if "dir" in w else {}), **speed(w["kt"])}


def pressure(mb):
    return {"mb": mb, "inHg": round(mb / maps.MB_PER_INHG, 2), "kPa": round(mb / 10, 2), "bar": round(mb / 1000, 4), "inWC": round(mb * 0.401463, 1)}


def distance(mi):
    return {"mi": mi, "km": round(mi * 1.609344, 2), "nmi": round(mi * 0.868976, 2)}


def rain(inches):
    return {"in": inches, "mm": round(inches * 25.4, 1)}


def height(ft):
    return {"ft": ft, "m": round(ft * 0.3048)}


def categories(doc):
    """{category: {"surface": {unit: value}, "alt": [...], "forecast": [...]}}, with only what the report has."""
    s, sky, radar = (doc.get(k) or {} for k in ("surface", "sky", "radar"))
    levels, hours = (doc.get("aloft") or {}).get("levels", []), (doc.get("forecast") or {}).get("hours", [])
    out = {}

    def put(category, part, value):
        if value not in (None, []):
            out.setdefault(category, {})[part] = value

    def up(rows, make):
        return [{**{k: r[k] for k in HEIGHTS}, **make(r)} for r in rows]

    def ahead(make):
        return [{"t": h["t"], **make(h)} for h in hours]

    for category, key in (("temp", "temp_f"), ("feels_like", "feels_like_f"), ("dew_point", "dew_point_f")):
        if key in s:
            put(category, "surface", temp(s[key]))
    put("temp", "alt", up(levels, lambda l: temp(l["temp_c"] * 1.8 + 32)))
    put("temp", "forecast", ahead(lambda h: temp(h["temp_f"])))
    if "humidity_pct" in s:
        put("humidity", "surface", {"pct": s["humidity_pct"]})
    if "wind" in s:
        put("wind", "surface", wind(s["wind"]))
    put("wind", "alt", up(levels, wind))
    put("wind", "forecast", ahead(lambda h: {**wind(h["wind"]), **({"gust": speed(h["gust_kt"])} if h.get("gust_kt") is not None else {})}))
    if "pressure_mb" in s:
        put("pressure", "sea_level", pressure(s["pressure_mb"]))        # as stations report it, not the pressure up at the ground
    put("pressure", "alt", up(levels, lambda l: pressure(l["mb"])))
    if "visibility_mi" in s:
        put("visibility", "surface", {**distance(s["visibility_mi"]), "or_more": s["visibility_mi"] >= maps.VIS_MAX_MI})
    if sky:
        put("cloud", "surface", {"pct": sky["cover_pct"]})
        put("cloud", "alt", [{"cover": l["cover"], "pct": l["pct"], **{f"{end}_{ref}": height(l[f"{end}_ft_{ref}"]) for end in ("base", "top") for ref in ("msl", "agl")}} for l in sky["layers"]])
    put("cloud", "forecast", ahead(lambda h: {"pct": h["cover_pct"]}))
    if radar:
        put("precip", "surface", {"kind": radar["precip"], "dbz": radar["dbz"]})
        put("precip", "alt", up(radar["profile"], lambda p: {"dbz": p["dbz"]}))
    put("precip", "forecast", ahead(lambda h: {"kind": h["precip"], **rain(h["precip_in"])}))
    if doc.get("rainfall"):
        r = doc["rainfall"]
        put("rainfall", "surface", {**rain(r["rain_24h_in"]), "hours": 24, "mostly_snow": r["mostly_snow"]})
    if doc.get("vapor"):
        put("vapor", "surface", {"mm": doc["vapor"]["pw_mm"], "in": doc["vapor"]["pw_in"]})
    for part, ft in (("ground_msl", doc.get("elev_ft")), ("ceiling_agl", sky.get("ceiling_ft_agl")), ("pressure_altitude", s.get("pressure_altitude_ft")),
                     ("density_altitude", s.get("density_altitude_ft")), ("density_altitude_dry", s.get("density_altitude_dry_ft"))):
        if ft is not None:
            put("height", part, height(ft))
    return out
