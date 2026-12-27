#!/usr/bin/env python3
"""
Chooses the weights of our temperature model (tempmodel.py), and scores it against stations and days it never saw.

  python3 tools/fit_temperature.py --cache DIR [--year 2026] [--write]

Downloads (once, into DIR, about 2 GB for a year): airport reports from NOAA's MADIS archive, the GFS run that was out at
the time, and the U.S. Climate Reference Network (USCRN), 4 times a day on the 5th, 12th, 19th and 26th of each month.
Every spot is estimated from the airports around it, never from itself, at the station's own height.

  chosen on:  the 5th and 19th; half the climate stations, and 4 airports in 5
  scored on:  the 12th and 26th; the other climate stations, the other airports, and western fire-weather stations
              (RAWS, the 12th only)

Which half a station is in comes from a hash of its name, so it never changes. USCRN never feeds the airport maps, and is
the best test. Don't try ideas against the scored half: then it stops being a test. --write saves data/temperature-model.json.
"""
from __future__ import annotations
import argparse, csv, gzip, hashlib, io, json, os, pickle, re, sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from multiprocessing import Pool

import numpy as np
from scipy.io import netcdf_file            # only this tool needs scipy

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import aloft, maps, tempmodel

MADIS = "https://madis-data.ncep.noaa.gov/madisPublic1/data/archive"
USCRN = "https://www.ncei.noaa.gov/pub/data/uscrn/products"
FIT_DAYS, SCORE_DAYS, HOURS = (5, 19), (12, 26), (3, 9, 15, 21)
CLIMATE, AIRPORT, FIRE = 0, 1, 2
RIDGE, CLIMATE_WEIGHT = 30.0, 3.0           # climate stations are few, and stand where airports don't
SKY = {"SKC": 0, "CLR": 0, "FEW": 1, "SCT": 2, "BKN": 3, "OVC": 4, "VV": 4}


def fraction(name, n):
    return int(hashlib.sha256(name.encode()).hexdigest(), 16) % n


def fetch(url, rng=None):
    for k in range(5):
        try:
            return aloft._get(url, rng, timeout=120)
        except Exception as e:
            if getattr(e, "code", 0) == 404 or k == 4:
                raise


def madis(url):
    return netcdf_file(io.BytesIO(gzip.decompress(fetch(url))), mmap=False).variables


def words(a):
    return [b"".join(r).split(b"\0")[0].decode("latin1").strip() for r in a]


def saved(make):
    """Keeps what make(when) returns in the cache folder."""
    def get(cache, when):
        path = os.path.join(cache, make.__name__, f"{when:%Y%m%d%H}.pkl")
        if not os.path.exists(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            out = make(when)
            with open(path + ".part", "wb") as f:
                pickle.dump(out, f)
            os.replace(path + ".part", path)
        with open(path, "rb") as f:
            return pickle.load(f)
    return get


@saved
def metar(when):
    """{airport: (time, lat, lon, elevation m, temp C, dew point C, wind kt, sky)}: the newest report of the last 90 minutes."""
    best, t1 = {}, when.timestamp()
    for h in (when - timedelta(hours=1), when):
        f = madis(f"{MADIS}/{h:%Y/%m/%d}/point/metar/netcdf/{h:%Y%m%d_%H}00.gz")
        ids, raws = words(f["stationName"].data), words(f["rawMETAR"].data)
        v = {k: np.asarray(f[k].data, float) for k in ("latitude", "longitude", "elevation", "timeObs", "temperature", "tempFromTenths", "dewpoint", "dpFromTenths", "windSpeed")}
        for i, sid in enumerate(ids):
            lat, lon, elev, t = (v[k][i] for k in ("latitude", "longitude", "elevation", "timeObs"))
            if not (23 <= lat <= 51 and -127.5 <= lon <= -64 and -500 < elev < 5000 and t1 - 5400 < t <= t1 + 300):
                continue
            temp = next((x for x in (v["tempFromTenths"][i], v["temperature"][i]) if 200 < x < 335), None)
            dew = next((x for x in (v["dpFromTenths"][i], v["dewpoint"][i]) if 190 < x < 315), np.nan)
            if temp is None or (sid in best and best[sid][0] >= t):
                continue
            sky = max((SKY[m] for m in re.findall(r"\b(SKC|CLR|FEW|SCT|BKN|OVC|VV)\d*", raws[i].split(" RMK")[0])), default=np.nan)
            wind = v["windSpeed"][i]
            best[sid] = (t, lat, lon, elev, temp - 273.15, dew - 273.15, wind * tempmodel.KT if 0 <= wind < 80 else np.nan, sky)
    return best


@saved
def gfs(when):
    """tempmodel.py's fields, from the newest run at least 4 hours old."""
    run = when - timedelta(hours=4)
    run = run.replace(hour=run.hour // 6 * 6)
    fh = int((when - run).total_seconds() // 3600)
    u = aloft.url(run, fh)
    return {k: aloft.decode(fetch(u, rng)).astype(np.float32) for k, rng in tempmodel.wanted(fetch(u + ".idx").decode(), fh).items()}


@saved
def fire(when):
    """{station: (time, lat, lon, elevation m, temp C)} for the RAWS stations that reported within 25 minutes."""
    f = madis(f"{MADIS}/{when:%Y/%m/%d}/LDAD/mesonet/netCDF/{when - timedelta(hours=1):%Y%m%d_%H}00.gz")
    rows = np.nonzero(np.array(words(f["dataProvider"].data)) == "RAWS")[0]
    out = {}
    for sid, i in zip(words(f["stationId"].data[rows]), rows):
        lat, lon, elev, t, temp = (float(f[k].data[i]) for k in ("latitude", "longitude", "elevation", "observationTime", "temperature"))
        checked = f["temperatureDD"].data[i].decode("latin1") in ("S", "V", "C")
        off = abs(t - when.timestamp())
        if checked and 24 <= lat <= 50 and -125 <= lon <= -66 and -50 < elev < 4200 and 220 < temp < 330 and off <= 1500:
            if sid not in out or abs(out[sid][0] - when.timestamp()) > off:
                out[sid] = (t, lat, lon, elev, temp - 273.15)
    return out


def climate(cache, cases):
    """{time: [(station, lat, lon, height m, temp C)]} from USCRN, 5-minute averages on the hour."""
    path = os.path.join(cache, f"uscrn-{cases[0].year}.pkl")
    if not os.path.exists(path):
        height = {r["WBAN"].strip(): float(r["ELEVATION"]) * 0.3048 for r in csv.DictReader(io.StringIO(fetch(f"{USCRN}/stations.tsv").decode()), delimiter="\t")
                  if re.fullmatch(r"-?\d+", r["ELEVATION"].strip()) and r["WBAN"].strip()}
        base, out = f"{USCRN}/hourly02/{cases[0].year}/", {}
        want = {f"{t:%Y%m%d%H}00": t for t in cases}
        with ThreadPoolExecutor(6) as ex:
            for text in ex.map(lambda n: fetch(base + n).decode(), sorted(set(re.findall(r"CRNH0203-[^\"<>]*?\.txt", fetch(base).decode())))):
                for c in map(str.split, text.splitlines()):
                    t = want.get(c[1] + c[2])
                    if t and float(c[8]) > -90 and c[0] in height and 24 < float(c[7]) < 50 and -125 < float(c[6]) < -66:
                        out.setdefault(t, []).append((c[0], float(c[7]), float(c[6]), height[c[0]], float(c[8])))
        with open(path, "wb") as f:
            pickle.dump(out, f)
    with open(path, "rb") as f:
        return pickle.load(f)


def case(args):
    """Every spot at one time: {name, kind, west, hour, day, real temp, our columns, the airports' average, today's rivals}."""
    cache, when, stations = args
    try:
        m, g = metar(cache, when), gfs(cache, when)
        raws = fire(cache, when) if when.day == SCORE_DAYS[0] else {}
    except Exception as e:
        print(f"{when:%Y-%m-%d %H}Z left out: {type(e).__name__}: {e}", file=sys.stderr)
        return None
    ids = np.array(list(m))
    lat, lon, elev, temp, dew, wind, sky = np.array([m[i][1:] for i in ids], float).T
    z = elev / 1000
    rng = np.random.default_rng(int(f"{when:%Y%m%d%H}"))
    inside = np.nonzero((lat > 24.5) & (lat < 49.5) & (lon > -124.9) & (lon < -66.5))[0]
    some = np.concatenate([rng.permutation(inside[side])[:250] for side in (lon[inside] < -103, lon[inside] >= -103)])
    spots = [(*r, CLIMATE) for r in stations] + [(ids[i], lat[i], lon[i], elev[i], temp[i], AIRPORT) for i in some] + [(k, *v[1:], FIRE) for k, v in raws.items()]
    name = np.array([s[0] for s in spots])
    plat, plon, pz, real, kind = np.array([s[1:] for s in spots], float).T
    pz /= 1000
    land = tempmodel.Land(maps.load_elevation(), maps.FINE)
    skip = (name[:, None] == ids) | (maps._d2(plat, plon, lat, lon) < 0.25)
    base, cols = tempmodel.columns(plat, plon, pz, tempmodel.Airports(lat, lon, z, temp, dew, wind, sky, land, g), land, g, when.timestamp(), skip)
    # today's rivals: the nearest airport, and the fit between airports alone (maps.at_elevation, at a spot instead of a cell)
    d2 = np.where(skip, 1e12, maps._d2(plat, plon, lat, lon))
    a, b = maps._fit(maps._d2(lat, lon, lat, lon), z, temp, maps.LAPSE_C_KM, maps.LAPSE_LIMITS)
    pa, pb = maps._fit(d2, z, temp, maps.LAPSE_C_KM, maps.LAPSE_LIMITS)
    fit = pa + pb * pz + maps._spread(d2, temp - a - b * z)
    ok = np.isfinite(base) & np.isfinite(fit)
    out = {"name": name, "kind": kind, "west": plon < -103, "day": np.full(len(name), when.day), "real": real, "base": base, "cols": cols,
           "nearest": temp[d2.argmin(axis=1)], "fit": fit}
    return {k: v[ok] for k, v in out.items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", required=True)
    ap.add_argument("--year", type=int, default=2026)
    ap.add_argument("--write", action="store_true")
    args = ap.parse_args()
    now = datetime.now(timezone.utc)
    cases = [t for m in range(1, 13) for d in sorted(FIT_DAYS + SCORE_DAYS) for h in HOURS if (t := datetime(args.year, m, d, h, tzinfo=timezone.utc)) < now - timedelta(hours=12)]
    os.makedirs(args.cache, exist_ok=True)
    stations = climate(args.cache, cases)
    with Pool(4) as pool:
        got = [g for g in pool.imap(case, [(args.cache, t, stations.get(t, [])) for t in cases]) if g]
    d = {k: np.concatenate([g[k] for g in got]) for k in got[0]}
    names, back = np.unique(d["name"], return_inverse=True)
    kept_back = np.where(d["kind"] == CLIMATE, np.array([fraction(n, 2) == 1 for n in names])[back], np.array([fraction(n, 5) == 0 for n in names])[back])
    use = np.isin(d["day"], FIT_DAYS) & ~kept_back & (d["kind"] != FIRE)
    size = d["cols"][use].std(axis=0)
    x, y = d["cols"][use] / size, (d["real"] - d["base"])[use]
    w = np.where(d["kind"][use] == CLIMATE, CLIMATE_WEIGHT, 1.0)[:, None]
    weights = np.linalg.solve((x * w).T @ x + RIDGE * np.eye(x.shape[1]), (x * w).T @ y) / size
    print(f"{len(got)} times; weights chosen on {use.sum():,} readings")
    said = {"nearest airport": d["nearest"], "fit between airports": d["fit"], "this model": d["base"] + d["cols"] @ weights}
    score = np.isin(d["day"], SCORE_DAYS) & (kept_back | (d["kind"] == FIRE))
    print("\nTypical error (bias) in F, on days and stations never used")
    for kind, label in ((CLIMATE, "climate stations"), (AIRPORT, "airports"), (FIRE, "fire-weather stations")):
        for west, side in ((True, "West"), (False, "East")):
            q = score & (d["kind"] == kind) & (d["west"] == west)
            print(f"  {label + ', ' + side:28s} n={q.sum():6d}  " + "  ".join(f"{k}: {np.abs(e).mean():.2f} ({e.mean():+.2f})" for k, v in said.items() for e in [(v - d["real"])[q] * 1.8]))
    if args.write:
        with open(tempmodel.FILE, "w") as f:
            json.dump({"made_by": "tools/fit_temperature.py", "year": args.year, "times": len(got), "readings": int(use.sum()), "columns": tempmodel.COLUMNS,
                       "weights": [float(f"{v:.5g}") for v in weights]}, f, indent=1)
            f.write("\n")
        print(f"\nwrote {tempmodel.FILE}")


if __name__ == "__main__":
    main()
