#!/usr/bin/env python3
"""
How good is the point report (point.py)? Scores it live against measurements that didn't go into it.

  python3 tools/score_point.py [--stations other.csv] [--no-sky] [--no-model]

1. Airports held back. One airport in five (picked by a hash of its name, so always the same ones) is taken out of the
   airport reports, every product is rebuilt without them, and the report at each is compared with what it measured.
   The same reports read "whatever the nearest remaining airport says" as a baseline to beat. The held-back airports
   are never seen by the build, but they're the same kind of station as the ones that are, on similar sites.
   Canada and Mexico are also scored on their own: there are fewer airports there, and the models were made in the US.
   Visibility is the nearest station's by design, so there it only shows how far that can be trusted.
2. Rain and snow, with those: radar against the weather they reported. The radar mosaic doesn't use airport weather.
3. Winds aloft against pilots' and airliners' reports (AIREPs and PIREPs) made since the model run started. The model
   takes in aircraft reports from before its run, but can't have seen these.
4. --stations: any other network, as a CSV with the columns lat, lon and any of temp_f, dew_point_f, humidity_pct,
   pressure_mb, wind_kt, scored against the full build. Networks that never feed airport reports (home stations, USCRN)
   are the most independent test of the surface maps, which are made from airport reports alone.

Don't tune point.py or maps.py on the held-back airports: then they stop being a test.
"""
from __future__ import annotations
import argparse, csv, gzip, hashlib, io, math, os, sys, time, urllib.request
from datetime import datetime

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import aloft, clouds, maps, point

AIREPS = "https://aviationweather.gov/data/cache/aircraftreports.cache.csv.gz"
FALLING = ("RA", "SN", "DZ", "PL", "GS", "GR", "UP", "SG")


def held_back(sid):
    return int(hashlib.sha256(sid.encode()).hexdigest(), 16) % 5 == 0


def rounded(v):
    return round(round(v * 10) / 10, 1)


def line(name, unit, got, base=None):
    """got, base: errors (report minus measured)."""
    e = np.array(got, float)
    if not len(e):
        return print(f"  {name:12s} nothing to compare")
    s = f"  {name:12s} n={len(e):5d}  typical error {np.abs(e).mean():5.2f} {unit:4s}{'' if (e >= 0).all() else f' bias {e.mean():+5.2f}'}  9 in 10 within {np.percentile(np.abs(e), 90):5.2f}"
    if base:
        s += f"   | nearest airport: {np.abs(np.array(base, float)).mean():5.2f}, 9 in 10 within {np.percentile(np.abs(base), 90):5.2f}"
    print(s)


def ceiling(layers):
    return min((ft for c, ft in layers if c in ("BKN", "OVC")), default=None)


def table(name, pairs):
    """pairs: [(said, was)] of yes/no."""
    hit, false, miss = (sum(1 for s, w in pairs if (s, w) == k) for k in ((True, True), (True, False), (False, True)))
    print(f"  {name:28s} n={len(pairs):5d}  caught {hit} of {hit + miss}, false alarms {false}")


def airports(c, storm, args):
    test = [o for o in c.surface if held_back(o["id"])]
    c.surface = [o for o in c.surface if not held_back(o["id"])]
    skies = {r["id"]: r["layers"] for r in c.reports}
    c.reports = [r for r in c.reports if not held_back(r["id"])]
    m = maps.Maps(c, model=args.model)
    m._load_model()
    m.build()
    vol = None
    if args.sky:
        from cloud3d import Cloud3D
        vol = Cloud3D(c, storm)
        vol.refresh()
    print(f"\n1. {len(test)} airports held back, everything rebuilt from the other {len(c.surface)}"
          f"{'' if m.modelled else ' (without the temperature model)'}")
    for name, letter in (("United States", "K"), ("Canada", "C"), ("Mexico", "M")):
        some = [o for o in test if o["id"].startswith(letter)]
        print(f"\n {name}: {len(some)} airports")
        compare(some, c, m, vol, storm, skies)


def compare(test, c, m, vol, storm, skies):
    got, base = {}, {}
    ceil, near_ceil, rain, vis, clear = [], [], [], [], []
    for o in test:
        doc = point.report(rounded(o["lat"]), rounded(o["lon"]), c, m, vol, storm)
        s = (doc or {}).get("surface")
        if not s:
            continue
        near = min(c.surface, key=lambda q: math.hypot(q["lat"] - o["lat"], (q["lon"] - o["lon"]) * math.cos(math.radians(o["lat"]))))
        f = lambda t: None if t is None else t * 9 / 5 + 32
        mb = lambda a: None if a is None else a * maps.MB_PER_INHG
        for k, said, was, there in (("temperature", s.get("temp_f"), f(o["temp_c"]), f(near["temp_c"])), ("dew point", s.get("dew_point_f"), f(o["dew_c"]), f(near["dew_c"])),
                                    ("pressure", s.get("pressure_mb"), mb(o["altim_inhg"]), mb(near["altim_inhg"])),
                                    ("wind speed", s.get("wind", {}).get("kt"), o["wind_kt"], near["wind_kt"])):
            if None not in (said, was, there):
                got.setdefault(k, []).append(said - was)
                base.setdefault(k, []).append(there - was)
        if o["vis_mi"] is not None and "visibility_mi" in s:
            vis.append((s["visibility_mi"], min(o["vis_mi"], 10)))
        if "radar" in doc:
            rain.append((doc["radar"]["precip"] not in ("none", "aloft"), any(x in w for w in o["wx"].split() if not w.startswith("VC") for x in FALLING)))
        if "sky" in doc and o["id"] in skies:
            was, said = ceiling(skies[o["id"]]), doc["sky"]["ceiling_ft_agl"]
            ceil.append((said is not None and said < 12000, was is not None and was < 12000))
            if near["id"] in skies:
                there = ceiling(skies[near["id"]])
                near_ceil.append((there is not None and there < 12000, was is not None and was < 12000))
    for k, unit in (("temperature", "F"), ("dew point", "F"), ("pressure", "mb"), ("wind speed", "kt")):
        line(k, unit, got.get(k, []), base.get(k))
    line("visibility", "mi", [a - b for a, b in vis])
    table("visibility under 3 miles", [(a < 3, b < 3) for a, b in vis])
    if ceil:
        table("ceiling below 12,000 ft", ceil)
        table("  the nearest airport's", near_ceil)
    table("rain or snow, by radar", rain)


def aircraft(a):
    print(f"\n3. Winds aloft (GFS {a.have[0]:%d %b %H}Z run) against aircraft reports made since the run started")
    text = gzip.decompress(aloft._get(AIREPS)).decode("utf-8", "replace").splitlines()
    head = next(i for i, l in enumerate(text) if l.startswith("receipt_time") or "observation_time" in l)
    spd, vec, temp, seen = [], [], [], set()
    for r in csv.DictReader(io.StringIO("\n".join(text[head:]))):
        try:
            la, lo, ft = float(r["latitude"]), float(r["longitude"]), float(r["altitude_ft_msl"])
            t = datetime.fromisoformat(r["observation_time"].replace("Z", "+00:00"))
        except (KeyError, ValueError, TypeError):
            continue
        if t <= a.have[0] or time.time() - t.timestamp() > 3 * 3600 or r["raw_text"] in seen:
            continue
        seen.add(r["raw_text"])
        w = point.winds(rounded(la), rounded(lo), a.gz, 0)
        if not w or not w["levels"][0]["ft_msl"] <= ft <= w["levels"][-1]["ft_msl"]:
            continue
        lv = w["levels"]
        z = [l["ft_msl"] for l in lv]
        u, v = (np.interp(ft, z, [-l["kt"] * fn(math.radians(l.get("dir", 0))) for l in lv]) for fn in (math.sin, math.cos))
        try:
            d, k = math.radians(float(r["wind_dir_degrees"])), float(r["wind_speed_kt"])
            spd.append(math.hypot(u, v) - k)
            vec.append(math.hypot(u + k * math.sin(d), v + k * math.cos(d)))
        except (KeyError, ValueError):
            pass
        if r.get("report_type") != "AIREP":
            continue                    # pilots often read out a temperature warmed by their own speed
        try:
            temp.append(np.interp(ft, z, [l["temp_c"] for l in lv]) - float(r["temp_c"]))
        except (KeyError, ValueError):
            pass
    line("wind speed", "kt", spd)
    line("wind vector", "kt", vec)
    line("temperature", "C", temp)


def others(path, c):
    m = maps.Maps(c)
    m.build()
    got = {}
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            doc = point.report(rounded(float(r["lat"])), rounded(float(r["lon"])), c, m)
            s = dict((doc or {}).get("surface") or {})
            s["wind_kt"] = s.get("wind", {}).get("kt")
            for k in ("temp_f", "dew_point_f", "humidity_pct", "pressure_mb", "wind_kt"):
                if r.get(k) not in (None, "") and s.get(k) is not None:
                    got.setdefault(k, []).append(s[k] - float(r[k]))
    print(f"\n4. {path}, against the full build")
    for k, e in got.items():
        line(k, "", e)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stations", help="CSV of another network's current readings")
    ap.add_argument("--no-sky", dest="sky", action="store_false", help="skip the clouds (a satellite download)")
    ap.add_argument("--no-model", dest="model", action="store_false", help="temperature from the airports alone, without the GFS")
    args = ap.parse_args()
    c = clouds.Clouds()
    c.load()
    if args.stations:
        others(args.stations, c)
    import storms
    s = storms.Storms()
    s.scan = storms.Scan(storms.latest())
    airports(c, s, args)
    a = aloft.Aloft()
    if aloft.eccodes is not None and a.build():
        aircraft(a)


if __name__ == "__main__":
    main()
