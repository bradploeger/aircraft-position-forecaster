#!/usr/bin/env python3
"""Scores MSCLO Traffic on real flights: replays a day of ADS-B history through the forecaster, with the routes the aircraft
themselves sent over ACARS standing in for SWIM's (there is no public SWIM archive), and compares each prediction with where
the aircraft went.

  ADS-B   https://github.com/adsblol/globe_history_2026/releases          v2026.12.22-planes-readsb-prod-0.tar.aa and .ab (3.5 GB)
  ACARS   https://github.com/adsblol/aircraft-data-links-2026/releases    adsblol-adl-acars_*.jsonl.zst and -vdl2_ from about four
                                                                          hours before the window to its end

  python3 tools/replay_history.py extract us.jsonl --hours 18 20 day.tar.aa day.tar.ab        about a minute; the archive isn't unpacked
  python3 tools/replay_history.py score us.jsonl --nasr nasr --acars acars/*.zst              about two minutes, 3 GB of memory

Needs numpy, orjson and zstandard. The data is adsb.lol's: ADS-B under the ODbL, ACARS under CC0. It isn't LADD-filtered, so keep it to
yourself; the output here is figures only.
"""
import argparse, array, collections, gzip, io, logging, math, multiprocessing, os, re, sys, tarfile, tempfile, time
import numpy as np
import orjson

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
AHEAD = (15, 30, 60, 120, 300, 600, 900)
GROUND = -9999.0


class Joined(io.RawIOBase):
    """The parts of a split archive as one file."""
    def __init__(self, paths):
        self.files = [open(p, "rb") for p in paths]

    def readable(self):
        return True

    def readinto(self, b):
        while self.files:
            n = self.files[0].readinto(b)
            if n:
                return n
            self.files.pop(0)
        return 0


def trim(job):
    raw, h0, h1 = job
    try:
        j = orjson.loads(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)
    except (ValueError, OSError):
        return None
    day = j["timestamp"] // 86400 * 86400
    off, flight, sel, cat, out = j["timestamp"] - day, "", None, None, []
    for x in j["trace"]:
        t, o = x[0] + off, x[8]
        if o:
            flight, cat = (o.get("flight") or flight).strip(), o.get("category") or cat
            sel = o.get("nav_altitude_fms", o.get("nav_altitude_mcp", sel))
        if h0 * 3600 <= t <= h1 * 3600 and 24 <= x[1] <= 50 and -125 <= x[2] <= -66 and not x[6] & 1:
            out.append([round(t, 2), x[1], x[2], x[3], x[4], x[5], x[7], sel, flight])
    return orjson.dumps({"hex": j["icao"], "r": j.get("r"), "t": j.get("t"), "c": cat, "day": day, "p": out}) if len(out) > 5 else None


def extract(a):
    def traces():
        with tarfile.open(fileobj=io.BufferedReader(Joined(a.parts), 1 << 22), mode="r|") as t:
            for m in t:
                if m.isfile() and "trace_full" in m.name:
                    yield t.extractfile(m).read(), *a.hours
    n = 0
    with multiprocessing.Pool() as pool, open(a.out, "wb") as f:
        for r in pool.imap_unordered(trim, traces(), chunksize=16):
            if r:
                n += 1
                f.write(r + b"\n")
    print(n, "aircraft over the lower 48")


class Plane:
    def __init__(self, j):
        p = j["p"]
        self.r, self.type, self.cat, self.day = j["r"], j["t"], j["c"], j["day"]
        self.t, self.lat, self.lon = (np.array([x[i] for x in p]) for i in range(3))
        self.rest = np.array([[np.nan if v is None else GROUND if v == "ground" else v for v in x[3:8]] for x in p], np.float32)
        self.flight = [sys.intern(x[8]) for x in p]

    def message(self, hx, t):
        """What adsb.lol would have answered about it at time t, or None."""
        i = int(np.searchsorted(self.t, t, side="right")) - 1
        if i < 0 or t - self.t[i] > 60:
            return None
        alt, gs, trk, vr, sel = (None if v != v else float(v) for v in self.rest[i])
        d = {"hex": hx, "flight": self.flight[i], "r": self.r, "t": self.type, "category": self.cat, "lat": float(self.lat[i]), "lon": float(self.lon[i]),
             "seen_pos": t - self.t[i], "alt_baro": "ground" if alt == GROUND else alt, "gs": gs, "track": trk, "baro_rate": vr, "nav_altitude_mcp": sel}
        return {k: v for k, v in d.items() if v is not None}

    def at(self, t):
        """Where it really was, or None when there's a gap in the record."""
        i = int(np.searchsorted(self.t, t))
        if i == 0 or i >= len(self.t) or self.t[i] - self.t[i - 1] > 40:
            return None
        f = (t - self.t[i - 1]) / max(self.t[i] - self.t[i - 1], 1e-6)
        return self.lat[i - 1] + f * (self.lat[i] - self.lat[i - 1]), self.lon[i - 1] + f * (self.lon[i] - self.lon[i - 1])


class NoGate:
    """The history isn't checked against the LADD list: nothing from it is published."""
    version, open, stores = 1, True, []

    def __getattr__(self, _):
        return lambda *a, **k: False


def routes(paths, planes, nav):
    """[(time of day, ICAO address, parsed route)] in order, for the aircraft in planes."""
    import zstandard
    import acars
    tails = {re.sub(r"[^A-Z0-9]", "", p.r.upper()): h for h, p in planes.items() if p.r}
    day, out = next(iter(planes.values())).day, []
    for path in paths:
        with open(path, "rb") as f:
            lines = zstandard.ZstdDecompressor().stream_reader(f, read_across_frames=True).read().splitlines()
        for line in lines:
            if b"FPN" not in line:
                continue
            try:
                m = acars.read_message(orjson.loads(line))
            except (ValueError, KeyError):
                continue
            hx = m and (m[1] if m[1] in planes else tails.get(m[2]))
            r = acars.parse_fpn(m[3]) if hx else None
            if r:
                for fix, (lat, lon) in r["points"].items():
                    if fix not in nav.points:
                        nav.add(fix, lat, lon)
                out.append((m[0] - day, hx, r))
    return sorted(out, key=lambda x: x[0])


def score(a):
    import adsb_forecaster as af
    import swim_ingest
    logging.disable(logging.CRITICAL)
    with open(a.data, "rb") as f:
        planes = {j["hex"]: Plane(j) for j in map(orjson.loads, f)}
    tmp = tempfile.mkdtemp()
    swim = swim_ingest.SwimFusion({**swim_ingest.CONFIG, "nasr_dir": a.nasr, "plans_file": os.path.join(tmp, "p.json"), "sample_dir": tmp}, NoGate())
    swim.store.gate = None
    plans = routes(a.acars, planes, swim.nav)
    print(f"{len(planes)} aircraft; {len(plans)} routes sent by {len({p[1] for p in plans})} of them")
    day, first = next(iter(planes.values())).day, min(p.t[0] for p in planes.values())
    clock = [day]
    fc = af.Forecaster(clock=lambda: clock[0], swim=swim)
    layers, flying, res, k = fc.layers, {}, array.array("f"), 0
    waiting = {}
    for t in np.arange(first + 300, max(p.t[-1] for p in planes.values()) - AHEAD[-3], a.every):
        clock[0] = now = day + t
        ac = [m for m in (p.message(h, t) for h, p in planes.items()) if m]
        flying.update((m["hex"], m["flight"]) for m in ac)
        while k < len(plans) and plans[k][0] <= t:
            waiting[plans[k][1]] = plans[k][2]
            k += 1
        for hx in [h for h in waiting if flying.get(h)]:
            r = waiting.pop(hx)
            swim.store.upsert(flying[hx], hex=hx, route=r["route"], dep=r["dep"], arr=r["arr"])
        layers.adsb.add(ac, now)
        new = list(layers.adsb.new)
        layers.update(now)
        for hx in new:
            tr, ln = layers.adsb.fixes[hx], layers.links.by_hex.get(hx)
            if tr.on_ground:
                continue
            on = bool(ln and ln.confirmed and ln.tr is not None)
            truth = [planes[hx].at(tr.t - day + s) for s in AHEAD]
            line = af.destination(tr.lat, tr.lon, tr.trk, tr.gs * np.array(AHEAD) / 3600)[:2]
            ways = [(1 if on else 0, line)]
            if on:
                la, lo, _ = fc.report_leads([ln.tr], ln.tr.t, AHEAD)
                ways.append((2, (la[0], lo[0])))
            for tag, (la, lo) in ways:
                for i, g in enumerate(truth):
                    if g:
                        res.extend((AHEAD[i], tag, tr.alt, float(af.haversine_nm(la[i], lo[i], *g))))
    R = np.frombuffer(res, np.float32).reshape(-1, 4)
    fmt = lambda e: f"{np.median(e):7.2f} {np.percentile(e, 90):7.2f} {len(e):8,}" if len(e) else " " * 24
    for name, low, high in (("All altitudes", -1e9, 1e9), ("Below 18,000 ft", -1e9, 18000), ("18,000 ft and above", 18000, 1e9)):
        print(f"\n{name}: error in NM, median and 90th percentile, and samples\n seconds | every aircraft, straight | on a route: straight     | on a route: as published")
        for s in AHEAD:
            m = (R[:, 0] == s) & (R[:, 2] >= low) & (R[:, 2] < high)
            print(f"{s:8} | {fmt(R[m & (R[:, 1] < 2), 3])} | {fmt(R[m & (R[:, 1] == 1), 3])} | {fmt(R[m & (R[:, 1] == 2), 3])}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)
    p = sub.add_parser("extract"); p.set_defaults(run=extract)
    p.add_argument("out"); p.add_argument("parts", nargs="+"); p.add_argument("--hours", nargs=2, type=float, default=(18, 20), help="UTC")
    p = sub.add_parser("score"); p.set_defaults(run=score)
    p.add_argument("data"); p.add_argument("--acars", nargs="+", default=[]); p.add_argument("--nasr", default="nasr")
    p.add_argument("--every", type=float, default=60, help="seconds between ADS-B updates")
    a = ap.parse_args()
    a.run(a)
