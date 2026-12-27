#!/usr/bin/env python3
"""
How good are the 24-hour rainfall maps (rainfall.py)? Scores them on past days against gauges that didn't go into them.

  python3 tools/score_rain.py 2026-12-15 2026-12-25 [--hour 12] [--cache DIR]
  python3 tools/score_rain.py 2026-06-03 2026-08-26 --every 7 --usgs [--cache DIR]

Each day's maps are rebuilt from the archives with the server's own code, and compared at two networks it leaves out:

  CoCoRaHS   about 1,500 volunteers a day who read a plain gauge by hand each morning, and melt the snow in it
  USCRN      NOAA's climate reference stations: about 120, each with three heated, shielded gauges

beside the radar alone and NOAA's own gauge-corrected totals (MRMS MultiSensor, pass 1 an hour after the fact, pass 2 with more
gauges an hour later). NOAA may use USCRN as an input, so there its scores can flatter it. Places that were dry by both
gauge and radar are left out, or being right about dry weather would swamp everything.

MADIS carried only about 500 usable gauges before December 2026. --usgs adds USGS's own records to them, for about 1,750 in all,
so earlier days can be scored too. That's about a quarter of what the server gets now.

The settings in rainfall.py were chosen on 4-14 December 2026 and the Wednesdays from 3 June to 26 August 2026. Don't choose
them on the days you report.
"""
from __future__ import annotations
import argparse, csv, gzip, hashlib, io, json, os, re, sys, urllib.error
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import rainfall
from rainfall import GRID, MM_PER_IN

ARCHIVE = "https://madis-data.ncep.noaa.gov/madisPublic1/data/archive"
USGS = "https://api.waterdata.usgs.gov/ogcapi/v0/collections"
USCRN = "https://www.ncei.noaa.gov/pub/data/uscrn/products/hourly02"
WET_MM = 0.25


def getter(cache):
    def get(url):
        name = url.rsplit("/", 1)[1]
        path = cache and os.path.join(cache, "usgs-" + hashlib.sha256(url.encode()).hexdigest()[:20] if "?" in url else name)
        if path and os.path.exists(path):
            with open(path, "rb") as f:
                return f.read()
        data = rainfall._get(url)
        if path:
            with open(path + ".part", "wb") as f:
                f.write(data)
            os.replace(path + ".part", path)
        return data
    return get


def gauges_url(hour):
    t = datetime.fromtimestamp(hour, timezone.utc)
    return f"{ARCHIVE}/{t:%Y/%m/%d}/LDAD/hydro/netCDF/{t:%Y%m%d_%H}00.gz"


def maybe(f, *a):
    try:
        return f(*a)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def usgs_places(get):
    """{USGS station: (lat, lon)} for the rain gauges."""
    doc = json.loads(get(f"{USGS}/latest-continuous/items?f=json&parameter_code=00045&limit=10000"))
    return {f["properties"]["monitoring_location_id"]: f["geometry"]["coordinates"][1::-1] for f in doc["features"] if f["geometry"]}


def usgs_rows(get, start, end):
    """(series, station, time, inches) for every USGS rain gauge's reading after start and up to end."""
    stamp = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = get(f"{USGS}/continuous/items?f=csv&parameter_code=00045&datetime={stamp(start + 1)}/{stamp(end)}"
               "&properties=time_series_id,monitoring_location_id,time,value&skipGeometry=true&limit=50000").decode()
    rows = [(w["time_series_id"], w["monitoring_location_id"], w["time"], w["value"]) for w in csv.DictReader(io.StringIO(text))]
    if len(rows) >= 50000:                      # the most one answer can hold: ask for half at a time
        half = (start + end) // 2
        return usgs_rows(get, start, half) + usgs_rows(get, half, end)
    return rows


def usgs_day(get, end):
    """(lat, lon, mm) of the USGS gauges with a nearly complete 24 hours. Each reading is the rain since the one before."""
    got = {}
    for k in range(8):
        for series, station, t, v in usgs_rows(get, end - (k + 1) * 10800, end - k * 10800):
            try:
                got.setdefault((station, series), {})[datetime.fromisoformat(t).timestamp()] = float(v)
            except ValueError:
                pass
    best, places = {}, usgs_places(get)
    for (station, _), v in got.items():
        t = np.array(sorted(v))
        if len(t) < 20 or station not in places:
            continue
        step = np.median(np.diff(t))
        if len(t) >= 0.95 * 86400 / step and min(v.values()) >= 0 and len(t) > best.get(station, (0,))[0]:
            best[station] = len(t), sum(v.values()) * MM_PER_IN
    out = np.array([(*places[s], mm) for s, (_, mm) in best.items() if mm < 600]).reshape(-1, 3)
    k = (out[:, 0] > GRID.south) & (out[:, 0] < GRID.north) & (out[:, 1] > GRID.west) & (out[:, 1] < GRID.east)
    return out[k].T


def volunteers(get, end):
    """CoCoRaHS readings made within half an hour of the end: (lat, lon, mm)."""
    out = []
    for hour in (end - 3600, end):
        data = maybe(get, gauges_url(hour))
        if data is None:
            continue
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as f:
            for c in rainfall.netcdf_records(f, ("dataProvider", "latitude", "longitude", "observationTime", "precip24hr")):
                k = (rainfall._text(c["dataProvider"]) == b"CoCoRaHS") & (np.abs(c["observationTime"] - end) <= 1800) & (c["precip24hr"] >= 0) & (c["precip24hr"] < 1e6)
                out += zip(c["latitude"][k].tolist(), c["longitude"][k].tolist(), c["precip24hr"][k].tolist())
    return np.array(sorted(set(out))).reshape(-1, 3)


def reference(get, first, last):
    """{hour: [(lat, lon, mm)]} from every USCRN station's hourly file, for the days between two datetimes in one year."""
    year, dates = first.year, (f"{first:%Y%m%d}", f"{last:%Y%m%d}")
    names = sorted(set(re.findall(rf"CRNH0203-{year}-[A-Z]{{2}}_[^\"<>]*?\.txt", rainfall._get(f"{USCRN}/{year}/").decode())))
    out = {}
    with ThreadPoolExecutor(6) as ex:
        for text in ex.map(lambda n: get(f"{USCRN}/{year}/{n}").decode(), names):
            for w in map(str.split, text.splitlines()):
                if len(w) > 12 and dates[0] <= w[1] <= dates[1] and float(w[12]) >= 0:
                    t = datetime.strptime(w[1] + w[2], "%Y%m%d%H%M").replace(tzinfo=timezone.utc).timestamp()
                    out.setdefault(int(t), []).append((float(w[7]), float(w[6]), float(w[12])))
    return out


def reference_day(hours, end):
    sums = {}
    for k in range(24):
        for lat, lon, mm in hours.get(end - k * 3600, []):
            n, s = sums.get((lat, lon), (0, 0))
            sums[lat, lon] = n + 1, s + mm
    return np.array([(lat, lon, s) for (lat, lon), (n, s) in sums.items() if n == 24]).reshape(-1, 3)


def one_day(end, cache, ref, usgs=False):
    """[(network, part, {method: mm}, measured mm)], or None without the data."""
    get = getter(cache)
    span = [end - k * 3600 for k in range(24, -1, -1)]
    hours = []
    for h in span[1:]:
        rain = maybe(get, rainfall.mosaic_url("RadarOnly_QPE_01H", h))
        if rain is not None:
            hours.append(rainfall.radar_hour(rain, maybe(get, rainfall.mosaic_url("PrecipFlag", h))))
    gauges = [None if (d := maybe(get, gauges_url(h))) is None else rainfall.gauge_hour(d, h) for h in span]
    lat, lon, mm = rainfall.day_totals(gauges)
    if usgs:
        lat, lon, mm = (np.concatenate(p) for p in zip((lat, lon, mm), usgs_day(get, end)))
    if len(hours) < rainfall.MIN_HOURS or len(mm) < rainfall.MIN_GAUGES:
        return None
    total, snow = rainfall.add_up(hours)
    fixed, used, dropped = rainfall.correct(total, snow, lat, lon, mm)
    maps = {"radar alone": total, "corrected (ours)": fixed}
    for name, p in (("NOAA pass 1", "MultiSensor_QPE_24H_Pass1"), ("NOAA pass 2", "MultiSensor_QPE_24H_Pass2")):
        data = maybe(get, rainfall.mosaic_url(p, end))
        if data is not None:
            maps[name] = rainfall._cells_of(data, lambda v: np.maximum(v, 0))[0]
    out = []
    for net, v in (("CoCoRaHS", volunteers(get, end)), ("USCRN", reference_day(ref, end))):
        v = v[(v[:, 0] > GRID.south) & (v[:, 0] < GRID.north) & (v[:, 1] > GRID.west) & (v[:, 1] < GRID.east)]
        j, i = rainfall.cell_of(v[:, 0], v[:, 1])
        wet = ((v[:, 2] > WET_MM) | (total[j, i] > WET_MM)) & np.isfinite(total[j, i])
        west, snowy = v[:, 1] < -105, snow[j, i] > rainfall.SNOW_SHARE
        for part, k in (("everywhere", wet), ("rain, East", wet & ~west & ~snowy), ("rain, West", wet & west & ~snowy), ("snow", wet & snowy)):
            out.append((net, part, {n: m[j[k], i[k]].astype(float) for n, m in maps.items()}, v[k, 2]))
    return out, used, dropped


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("first"), ap.add_argument("last")
    ap.add_argument("--hour", type=int, default=12, help="UTC hour the 24 hours end (12-14 is when volunteers read their gauges)")
    ap.add_argument("--cache", help="folder to keep downloads in (about 110 MB a day)")
    ap.add_argument("--every", type=int, default=1, help="score every so many days")
    ap.add_argument("--usgs", action="store_true", help="add USGS's own records to the gauges, for days before December 2026")
    ap.add_argument("--jobs", type=int, default=4, help="days scored at once, about 300 MB of memory each")
    args = ap.parse_args()
    first, last = (datetime.fromisoformat(d).replace(tzinfo=timezone.utc) + timedelta(hours=args.hour) for d in (args.first, args.last))
    ref = reference(getter(args.cache), first - timedelta(days=1), last)
    ends = [int(first.timestamp()) + 86400 * k for k in range(0, (last - first).days + 1, args.every)]
    sums, days = {}, 0
    with ProcessPoolExecutor(args.jobs) as ex:
        for end, day in zip(ends, ex.map(one_day, ends, [args.cache] * len(ends), [ref] * len(ends), [args.usgs] * len(ends))):
            print(f"{datetime.fromtimestamp(end, timezone.utc):%Y-%m-%d %H}Z: " + ("not enough data" if day is None else f"{day[1]} gauges, {day[2]} left out"), flush=True)
            for net, part, got, true in day[0] if day else []:
                for name, v in got.items():
                    sums.setdefault((net, part, name), []).append((v, true))
            days += day is not None
    print(f"\n{days} days. Inches of water; error is the average miss, bias the total over or under.")
    print(f"{'':36s}{'places':>7s}{'error':>8s}{'bias':>7s}   1 inch or more: caught, false")
    before = None
    for (net, part, name), rows in sums.items():
        v, true = (np.concatenate(x) for x in zip(*rows))
        if before != (net, part) and len(true):
            print(f"{net}, {part}: average {true.mean() / MM_PER_IN:.2f} in")
            before = net, part
        if len(true):
            big, said = true >= MM_PER_IN, v >= MM_PER_IN
            print(f"    {name:32s}{len(true):7d}{np.abs(v - true).mean() / MM_PER_IN:8.3f}{100 * (v.sum() / true.sum() - 1):+6.0f}%   {(big & said).sum()} of {big.sum()}, {(said & ~big).sum()}")


if __name__ == "__main__":
    main()
