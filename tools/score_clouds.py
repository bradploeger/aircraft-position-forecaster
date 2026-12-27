#!/usr/bin/env python3
"""
Does moving the clouds help? Scores the cloud cover 15 minutes to 3 hours after past satellite pictures, against the
satellite pictures that followed.

  python3 tools/score_clouds.py 2026-12-05 2026-12-09 [--hours 3,9,15,20]

For each start time, the clouds are left still, carried along the motion measured from the pictures (motion.py, as
point.py does), and carried by the GFS wind at their height. From an hour on there's also the GFS model's own cloud
cover, and the mix forecast.py uses (MODEL_SHARE). Everything a method uses was out by the start time: the model run is
at least 4 hours old. Needs eccodes and about 40 MB a start time.

Printed, over the lower 48, for each time ahead: the average error in percent cover (lower is better), and of all the
cells that were or were said to be mostly cloudy, the share where both agreed (higher is better).

MODEL_SHARE was chosen on December 3, 7, 11, 15, 19 and 23, 2026, so score other days.
"""
from __future__ import annotations
import argparse, math, os, sys
from datetime import datetime, timedelta, timezone

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import aloft, cloud3d, forecast, goes, motion, storms

LEADS_MIN = (15, 30, 60, 120, 180)
GRID = goes.Grid()
J, I = np.mgrid[0:GRID.ny, 0:GRID.nx].astype(np.float32)
AREA = np.ix_((GRID.lats() >= 25) & (GRID.lats() <= 49), (GRID.lons() >= -124) & (GRID.lons() <= -67))


def sample(a, y, x):
    """a (2D) read at fractional rows y and columns x, held at the edges."""
    y, x = np.clip(y, 0, a.shape[0] - 1), np.clip(x, 0, a.shape[1] - 1)
    j, i = np.minimum(y.astype(int), a.shape[0] - 2), np.minimum(x.astype(int), a.shape[1] - 2)
    fy, fx = y - j, x - i
    return (a[j, i] * (1 - fy) + a[j + 1, i] * fy) * (1 - fx) + (a[j, i + 1] * (1 - fy) + a[j + 1, i + 1] * fy) * fx


def picture(when, tops=False):
    """(satellite time, cloud fraction per height band, cloud tops or None) of the last scan by `when`."""
    def files(product, decode):
        return [decode(goes._get(f"https://{b}.s3.amazonaws.com/{goes.at(b, product, when)}")) for b in goes.SATELLITES.values()]
    ccl = files("ABI-L2-CCLC", goes.decode_ccl)
    return ccl[0].time, goes.bands(ccl, GRID), goes.tops(files("ABI-L2-ACHAC", goes.decode_acha), GRID) if tops else None


def weather(when):
    """(satellite time, bands, motion.py's fields) with the radar in, as cloud3d.py builds them (airport reports left out)."""
    t, cf, top = picture(when, tops=True)
    levels = storms.pooled_at(storms.stamp_at(when), cloud3d.Z0 + cloud3d.DZ * (cloud3d.NZ - 1))[1]
    cloud, dbz, _ = cloud3d.build(cf, top, [], GRID, storms.pooled_volume(levels, cloud3d.Z0, cloud3d.DZ, cloud3d.NZ))
    return t, cf, motion.fields(cloud, dbz, cloud3d.Z0, cloud3d.DZ)


def model(start):
    """(wind as (dy, dx) in cells an hour per motion.py height range on its tiles, [total cover 0..1 at 0, 1, 2, 3 h])."""
    run = start - timedelta(hours=4)
    run = run.replace(hour=run.hour // 6 * 6, minute=0, second=0, microsecond=0)
    fh = round((start - run).total_seconds() / 3600)
    u = aloft.url(run, fh)
    f = {k: aloft.decode(aloft._get(u, rng)) for k, rng in aloft.wanted(aloft._get(u + ".idx").decode()).items() if k[0] != "TMP"}
    cover = []
    for h in range(4):
        u = aloft.url(run, fh + h)
        cover.append(aloft.decode(aloft._get(u, forecast.wanted(aloft._get(u + ".idx").decode(), fh + h)["cloud"])) / 100)
    rows, cols = motion.centres(GRID.ny, GRID.nx)
    lat, lon = np.meshgrid(GRID.lats()[rows], GRID.lons()[cols], indexing="ij")
    ft = [aloft.pressure_ft(mb) for mb in aloft.LEVELS_MB]
    dy, dx = [], []
    for km in motion.LAYER_MID_KM:
        k = float(np.interp(km / goes.FT, ft, range(len(ft))))
        a = min(int(k), len(ft) - 2)
        at = lambda v: sample(f[v, aloft.LEVELS_MB[a]] * (1 - k + a) + f[v, aloft.LEVELS_MB[a + 1]] * (k - a), (aloft.NORTH - lat) / aloft.STEP, (lon - aloft.WEST) / aloft.STEP)
        dy.append(-at("VGRD") * aloft.KT_PER_MS / 60 / GRID.step)
        dx.append(at("UGRD") * aloft.KT_PER_MS / 60 / GRID.step / np.cos(np.radians(lat)))
    return (np.array(dy), np.array(dx)), cover


def moved(cf, rate, hours):
    """The bands carried along a rate for some hours."""
    rows, cols = motion.centres(GRID.ny, GRID.nx)
    ty, tx = (J - rows[0]) / motion.TILE, (I - cols[0]) / motion.TILE
    out = []
    for n, km in enumerate(goes.BAND_MID_KM):
        k = float(np.interp(km, motion.LAYER_MID_KM, range(len(motion.LAYER_MID_KM))))
        a = min(int(k), len(motion.LAYER_MID_KM) - 2)
        dy, dx = (sample(r[a] * (1 - k + a) + r[a + 1] * (k - a), ty, tx) for r in rate)
        out.append(sample(cf[n], J - dy * hours, I - dx * hours))
    return np.array(out)


def case(start):
    """{(minutes ahead, method): (error, agreement)}"""
    before, _, old = weather(start - timedelta(minutes=15))
    t0, cf, new = weather(start)
    m = motion.Motion()
    m.update(old, new, (t0 - before).total_seconds() / 60)
    wind, cover = model(start)
    seen = np.isfinite(cf).all(axis=0)
    cf = np.nan_to_num(cf)
    out = {}
    for ahead in LEADS_MIN:
        t, truth, _ = picture(start + timedelta(minutes=ahead))
        h = (t - t0).total_seconds() / 3600
        said = {"still": cf.max(axis=0), "measured motion": moved(cf, (m.dy, m.dx), h).max(axis=0), "winds aloft": moved(cf, wind, h).max(axis=0)}
        if ahead >= 60:
            said["GFS"] = sample(cover[ahead // 60], (aloft.NORTH - GRID.north + J * GRID.step) / aloft.STEP, (GRID.west + I * GRID.step - aloft.WEST) / aloft.STEP)
            share = float(np.interp(h, *forecast.MODEL_SHARE))
            said["motion and GFS"] = share * said["GFS"] + (1 - share) * said["measured motion"]
        ok = (seen & np.isfinite(truth).all(axis=0))[AREA]
        was = truth.max(axis=0)[AREA][ok]
        for k, v in said.items():
            v = v[AREA][ok]
            either = ((v >= 0.5) | (was >= 0.5)).sum()
            out[ahead, k] = float(np.abs(v - was).mean()), float(((v >= 0.5) & (was >= 0.5)).sum() / either) if either else math.nan
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("days", nargs="+", help="YYYY-MM-DD, within the last few weeks (the GFS isn't kept longer)")
    ap.add_argument("--hours", default="3,9,15,20", help="start times, UTC")
    args = ap.parse_args()
    got = []
    for d in args.days:
        for h in args.hours.split(","):
            start = datetime.strptime(d, "%Y-%m-%d").replace(hour=int(h), tzinfo=timezone.utc)
            try:
                got.append(case(start))
                print(f"{start:%Y-%m-%d %H}Z", file=sys.stderr)
            except Exception as e:
                print(f"{start:%Y-%m-%d %H}Z left out: {type(e).__name__}: {e}", file=sys.stderr)
    if not got:
        sys.exit("nothing to score")
    print(f"{len(got)} start times\nminutes  method            error  agreement  better than still")
    for key in got[0]:
        a, s = (np.array([g[k] for g in got]) for k in (key, (key[0], "still")))
        better = "" if key[1] == "still" else f"{(a[:, 0] < s[:, 0]).sum()} of {len(got)}"
        print(f"{key[0]:7d}  {key[1]:16s} {a[:, 0].mean() * 100:5.1f}%  {np.nanmean(a[:, 1]) * 100:8.1f}%  {better}")


if __name__ == "__main__":
    main()
