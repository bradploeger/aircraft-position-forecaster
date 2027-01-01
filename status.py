"""
The status page for the forecaster and MSCLO, served by feed_server.py at /status (HTML) and /v2/status (JSON).

- The forecaster's part comes from status.json, which adsb_forecaster.py writes every minute: aircraft tracked
  now and every 5 minutes over the last 24 hours, adsb.lol queries per hour, and its error model.
- Requests: RequestCounter keeps a plain count of requests per type per hour for 24 hours (point, circle, box,
  all, hex, callsign, reg for traffic; clouds, 3D clouds, radar, maps and the loop for MSCLO). Only the type
  and the hour: no location, address, header or anything else about who asked. Saved to requests.json.
- MSCLO's part comes from the products built inside feed_server.py (airport reports, satellite cloud layers,
  radar, 3D clouds and their loop, surface maps, winds aloft, water vapor, object storage). ProductWatch looks at each
  every 30 s and counts a build whenever the product's data changes. Build counts start again when
  feed_server.py restarts.

The page is plain HTML and SVG with its stylesheet at /status.css: MSCLO's Content-Security-Policy allows
no inline styles or scripts. It reloads itself every minute. Nothing on it is about any user.
"""
from __future__ import annotations
import html, json, math, os, threading, time
from collections import deque
from datetime import datetime, timezone

WATCH_EVERY_S = 30
KEEP_S = 86400
PHASE_NAMES = {"ground": "On the ground", "cruise": "Cruise", "climb_desc": "Climbing or descending",
               "turning": "Turning", "terminal": "Near an airport", "route": "Following its route"}


# ----------------------------------------------------------------------------- request counts
TRAFFIC_TYPES = ("point", "circle", "box", "all", "hex", "callsign", "reg", "traffic", "traffic-all", "routes")
MSCLO_TYPES = ("clouds", "clouds-us", "clouds-3d", "frames", "frame", "storms-us", "storms", "maps", "weather")
OTHER_TYPES = ("health", "status", "unknown")
TYPE_NAMES = {"point": "Point (/v2/point)", "circle": "Circle (/v2/lat/lon/dist)", "box": "Box", "all": "All aircraft",
              "hex": "By MSCLO id", "callsign": "By callsign", "reg": "By registration (gone)",
              "traffic": "MSCLO Traffic near a point", "traffic-all": "MSCLO Traffic, all aircraft", "routes": "MSCLO Traffic routes",
              "clouds": "Airport clouds near a point", "clouds-us": "3D clouds, whole country", "clouds-3d": "3D clouds near a point",
              "frames": "Loop index", "frame": "Loop picture", "storms-us": "Radar, whole country", "storms": "Radar near a point",
              "maps": "Surface maps and winds aloft", "weather": "Weather at a point", "health": "Health", "status": "Status page", "unknown": "Unknown address"}


def group_of(kind):
    return "traffic" if kind in TRAFFIC_TYPES else "msclo" if kind in MSCLO_TYPES else "other"


class RequestCounter:
    """A plain count of requests per type for each hour of the last 24. Nothing else is kept."""
    SAVE_EVERY_S = 60

    def __init__(self, path=None, clock=time.time):
        self.path, self.clock = path, clock
        self.hours: dict[int, dict[str, int]] = {}
        self.lock = threading.Lock()
        self.saved = 0.0

    def add(self, kind):
        now = self.clock()
        h = int(now // 3600) * 3600
        with self.lock:
            counts = self.hours.setdefault(h, {})
            counts[kind] = counts.get(kind, 0) + 1
            for old in [k for k in self.hours if k <= h - KEEP_S]:
                del self.hours[old]
        if self.path and now - self.saved >= self.SAVE_EVERY_S:
            self.save()

    def doc(self, now=None):
        now = self.clock() if now is None else now
        h0 = int(now // 3600) * 3600 - 23 * 3600
        with self.lock:
            per_hour = [[h0 + 3600 * i, dict(self.hours.get(h0 + 3600 * i, {}))] for i in range(24)]
        totals, last = {}, per_hour[-1][1]
        for _, counts in per_hour:
            for k, n in counts.items():
                totals[k] = totals.get(k, 0) + n
        groups = {g: sum(n for k, n in totals.items() if group_of(k) == g) for g in ("traffic", "msclo", "other")}
        return {"per_hour": per_hour, "day": totals, "this_hour": last, "groups": groups}

    def save(self):
        self.saved = self.clock()
        with self.lock:
            doc = {str(k): v for k, v in self.hours.items()}
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(doc, f, separators=(",", ":"))
            os.replace(tmp, self.path)
        except OSError:
            pass

    def load(self):
        try:
            with open(self.path) as f:
                doc = json.load(f)
        except (OSError, ValueError, TypeError):
            return self
        now = self.clock()
        with self.lock:
            for k, v in doc.items():
                try:
                    h = int(k)
                except ValueError:
                    continue
                if now - h < KEEP_S and isinstance(v, dict):
                    self.hours[h] = {str(t): int(n) for t, n in v.items() if isinstance(n, int)}
        return self

    def run(self):
        while True:
            time.sleep(self.SAVE_EVERY_S)
            self.save()

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="request-counts").start()
        return self


# ----------------------------------------------------------------------------- MSCLO products
class Product:
    """One product: sample() says what it holds now.

    sample() returns None when the product is turned off, or a dict with: stamp (changes with every build),
    data_time (when its data is for, epoch s), size (bytes), note, error (bool), wanted (epoch s of the last
    request, for products built only while someone is watching)."""

    def __init__(self, name, sample, max_age_s, on_demand_s=None, about=""):
        self.name, self.sample, self.max_age_s, self.on_demand_s, self.about = name, sample, max_age_s, on_demand_s, about


class ProductWatch:
    def __init__(self, products, clock=time.time):
        self.products = products
        self.clock = clock
        self.started = clock()
        self.builds = {p.name: deque() for p in products}
        self.last = {p.name: None for p in products}
        self.lock = threading.Lock()

    def check(self):
        now = self.clock()
        with self.lock:
            for p in self.products:
                try:
                    s = p.sample()
                except Exception:
                    s = None
                stamp = s.get("stamp") if s else None
                if stamp is not None and stamp != self.last[p.name]:
                    self.builds[p.name].append(now)
                    self.last[p.name] = stamp
                b = self.builds[p.name]
                while b and now - b[0] > KEEP_S:
                    b.popleft()

    def run(self):
        while True:
            self.check()
            time.sleep(WATCH_EVERY_S)

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="status-watch").start()
        return self

    def doc(self):
        now = self.clock()
        out = []
        with self.lock:
            for p in self.products:
                try:
                    s = p.sample()
                except Exception:
                    s = {"error": True, "note": "couldn't be read"}
                row = {"name": p.name, "about": p.about, "builds_24h": len(self.builds[p.name]), "max_age_s": p.max_age_s}
                if s is None:
                    row["state"] = "off"
                    out.append(row)
                    continue
                dt = s.get("data_time")
                if s.get("time_of_change") and self.builds[p.name]:   # no data time of its own: when it last changed
                    dt = self.builds[p.name][-1]
                age = now - dt if dt else None
                watched = p.on_demand_s is None or now - (s.get("wanted") or 0) <= p.on_demand_s
                if s.get("error") and age is None:
                    state = "error"
                elif age is None:
                    state = "waiting" if watched else "idle"
                elif age > p.max_age_s:
                    state = "stale" if watched else "idle"
                else:
                    state = "ok"
                row.update(state=state, data_time=dt, age_s=None if age is None else round(age),
                           size=s.get("size"), note=s.get("note", ""))
                out.append(row)
        return {"started": self.started, "products": out}


def msclo_products(h):
    """The products of a feed_server Handler class h (any of them may be None: turned off)."""
    def stamp_of(dt):
        return dt.timestamp() if dt else None

    def clouds():
        c = h.clouds
        if c is None:
            return None
        return {"stamp": c.loaded or None, "data_time": c.loaded or None, "note": f"{len(c.reports):,} airports"}

    def sat():
        s = h.sat
        if s is None:
            return None
        sc = s.scan
        return {"stamp": sc.t if sc else None, "data_time": sc.t if sc else None, "size": len(s.data or b""),
                "error": bool(s.error), "note": "GOES-East, 5 height bands"}

    def storms():
        st = h.storms
        if st is None:
            return None
        sc = st.scan
        return {"stamp": stamp_of(sc.time) if sc else None, "data_time": stamp_of(sc.time) if sc else None,
                "size": len(sc.us) if sc else None, "error": bool(st.error), "wanted": st._wanted,
                "note": f"{len(sc.levels)} levels" if sc else ""}

    def cloud3d():
        c = h.cloud3d
        if c is None:
            return None
        v = c.volume
        with c._frames_lock:
            frames = len(c.frames)
        note = f"{frames} pictures in the loop"
        if c._backfilling:
            note += f", {c._backfilling} past ones still to build"
        if v is not None and v.meta.get("airports") is not None:
            note += f", {v.meta['airports']:,} airports"
        return {"stamp": stamp_of(v.time) if v else None, "data_time": stamp_of(v.time) if v else None,
                "size": len(v.us) if v else None, "error": bool(c.error), "wanted": c._wanted, "note": note}

    def maps():
        m = h.maps
        if m is None:
            return None
        return {"stamp": m.built or None, "data_time": m.built or None, "size": sum(len(g) for g in m.gz.values()),
                "note": f"{len(m.gz)} maps" + (", temperature by our model" if getattr(m, "modelled", False) else "")}

    def aloft():
        a = h.aloft
        if a is None:
            return None
        if not a.have:
            return {"stamp": None, "data_time": None}
        run, fh = a.have
        return {"stamp": run.timestamp() + fh * 3600, "data_time": run.timestamp(), "size": len(a.gz or b""),
                "note": f"GFS {run:%d %b %H}Z run, valid {fh:+d} h"}

    def forecast():
        f = getattr(h, "forecast", None)
        if f is None:
            return None
        t = f.run_time and f.run_time.timestamp()
        return {"stamp": t, "data_time": t, "note": f"{len(f.steps)} steps" if f.steps else ""}

    def rainfall():
        r = getattr(h, "rainfall", None)
        if r is None:
            return None
        return {"stamp": r.when, "data_time": r.when, "size": sum(len(g) for g in r.gz.values()),
                "note": f"{r.used:,} gauges, {r.dropped:,} left out" if r.when else ""}

    def vapor():
        v = getattr(h, "vapor", None)
        if v is None:
            return None
        t = v.scan or v.valid
        return {"stamp": v.built and v.built.timestamp(), "data_time": t and t.timestamp(), "size": len(v.gz or b""),
                "note": "" if v.gz is None else "satellites and model" if v.scan and v.valid else "satellites alone" if v.scan else "model alone"}

    def publisher():
        p = getattr(h, "publisher", None)
        if p is None:
            return None
        with p._cv:
            pending = len(p._pending)
        return {"stamp": p.sent or None, "time_of_change": True,
                "note": f"{p.sent:,} files sent since start, {pending} waiting"}

    return [
        Product("Airport reports", clouds, 20 * 60, about="METARs from the Aviation Weather Center, every 5 minutes"),
        Product("Satellite cloud layers", sat, 20 * 60, about="GOES-East Cloud Cover Layers, every 5 minutes"),
        Product("Radar", storms, 20 * 60, on_demand_s=600, about="MRMS 3D radar, every 4 minutes while watched"),
        Product("3D clouds and rain", cloud3d, 20 * 60, on_demand_s=600, about="Every 5 minutes while watched, 8-hour loop"),
        Product("Surface maps", maps, 45 * 60, about="National maps from airport reports, every 30 minutes"),
        Product("Winds aloft", aloft, 12 * 3600, about="GFS model, every 6 hours (age is from the model run)"),
        Product("Forecast", forecast, 14 * 3600, about="GFS model, two days for the point report, every 6 hours (age is from the model run)"),
        Product("24-hour rainfall", rainfall, 4 * 3600, about="MRMS radar corrected with MADIS gauges, every hour (age is from the end of the 24 hours)"),
        Product("Water vapor", vapor, 45 * 60, about="GOES-East and GOES-West precipitable water, GFS model under cloud, every 15 minutes"),
        Product("Object storage", publisher, 3600, about="Uploads for the viewers"),
    ]


# ----------------------------------------------------------------------------- the whole document
def read_forecaster(path, now=None):
    now = now or time.time()
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    doc["age_s"] = round(now - doc.get("generated", now))
    return doc


def status_doc(forecaster, msclo, feed_n, feed_age_s, now=None, requests=None):
    return {"now": now or time.time(), "forecaster": forecaster, "msclo": msclo, "requests": requests,
            "feed": {"aircraft": feed_n, "age_s": None if feed_age_s is None else round(feed_age_s, 1)}}


# ----------------------------------------------------------------------------- page
def _e(x):
    return html.escape(str(x))


def _utc(t, fmt="%H:%M"):
    return datetime.fromtimestamp(t, timezone.utc).strftime(fmt) if t else "–"


def _age(s):
    if s is None:
        return "–"
    s = abs(s)
    if s < 120:
        return f"{s:.0f} s"
    if s < 7200:
        return f"{s / 60:.0f} min"
    return f"{s / 3600:.1f} h"


def _size(b):
    if not b:
        return "–"
    for unit in ("B", "KB", "MB", "GB"):
        if b < 1024 or unit == "GB":
            return f"{b:.0f} {unit}" if unit == "B" else f"{b:.1f} {unit}"
        b /= 1024


def _nice(top):
    """A round axis top and step above top, with about 4 steps."""
    if top <= 0:
        return 4, 1
    raw = top / 4
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    return step * math.ceil(top / step), step


STATES = {"ok": ("✓", "OK", "good"), "idle": ("–", "Idle", "idle"), "waiting": ("…", "Waiting", "idle"),
          "stale": ("!", "Behind", "warning"), "error": ("✕", "Failing", "critical"), "off": ("–", "Off", "idle")}

W, H, L, R, T, B = 720, 220, 48, 64, 12, 28    # chart size and margins


def _x(t, t0):
    return L + (t - t0) / KEEP_S * (W - L - R)


def _hour_ticks(t0):
    out = []
    first = (t0 // 10800 + 1) * 10800
    for t in range(int(first), int(t0 + KEEP_S) + 1, 10800):
        x = _x(t, t0)
        out.append(f'<line class="grid" x1="{x:.1f}" x2="{x:.1f}" y1="{T}" y2="{H - B}"/>'
                   f'<text class="tick" x="{x:.1f}" y="{H - B + 18}" text-anchor="middle">{_utc(t)}</text>')
    return "".join(out)


def _y_axis(top, step):
    out = []
    v = 0.0
    while v <= top + 1e-9:
        y = H - B - v / top * (H - T - B)
        out.append(f'<line class="{"axis" if v == 0 else "grid"}" x1="{L}" x2="{W - R}" y1="{y:.1f}" y2="{y:.1f}"/>'
                   f'<text class="tick num" x="{L - 6}" y="{y + 4:.1f}" text-anchor="end">{v:,.0f}</text>')
        v += step
    return "".join(out)


def aircraft_chart(history, now):
    """Stacked areas: aircraft whose newest fix is ADS-B, and radar above them, over the last 24 hours."""
    t0 = now - KEEP_S
    pts = [p for p in history if p[0] >= t0]
    if len(pts) < 2:
        return '<p class="empty">The history fills in over the first hour after the forecaster starts.</p>'
    top, step = _nice(max(a + r for _, a, r in pts) * 1.05)
    y = lambda v: H - B - v / top * (H - T - B)
    runs, run = [], [pts[0]]
    for p in pts[1:]:                              # a gap of over 15 minutes: the forecaster was down
        if p[0] - run[-1][0] > 900:
            runs.append(run); run = []
        run.append(p)
    runs.append(run)
    areas = []
    for run in runs:
        xs = [_x(t, t0) for t, _, _ in run]
        lo = " ".join(f"{x:.1f},{y(a):.1f}" for x, (_, a, _) in zip(xs, run))
        hi = " ".join(f"{x:.1f},{y(a + r):.1f}" for x, (_, a, r) in zip(xs, run))
        base = f"{xs[-1]:.1f},{y(0):.1f} {xs[0]:.1f},{y(0):.1f}"
        lo_back = " ".join(f"{x:.1f},{y(a):.1f}" for x, (_, a, _) in reversed(list(zip(xs, run))))
        areas.append(f'<polygon class="s1" points="{lo} {base}"/>'
                     f'<polygon class="s2" points="{hi} {lo_back}"/>'
                     f'<polyline class="gap" points="{lo}"/>')
    hits = []
    for i, (t, a, r) in enumerate(pts):
        x0 = _x(pts[i - 1][0], t0) if i else _x(t, t0) - 4
        x1 = _x(pts[i + 1][0], t0) if i + 1 < len(pts) else _x(t, t0) + 4
        xa, xb = (x0 + _x(t, t0)) / 2, (x1 + _x(t, t0)) / 2
        hits.append(f'<g class="hit"><rect x="{xa:.1f}" y="{T}" width="{max(xb - xa, 1):.1f}" height="{H - T - B}"/>'
                    f'<line x1="{_x(t, t0):.1f}" x2="{_x(t, t0):.1f}" y1="{T}" y2="{H - B}"/>'
                    f'<title>{_utc(t)} UTC: {a + r:,} aircraft ({a:,} ADS-B, {r:,} radar)</title></g>')
    _, a, r = pts[-1]
    xe = _x(pts[-1][0], t0) + 6
    ya, yr = y(a / 2), y(a + r / 2)
    if abs(ya - yr) < 14:                          # keep the end labels apart
        yr = ya - 14
    labels = (f'<text class="lab" x="{xe:.1f}" y="{ya + 4:.1f}">ADS-B</text>'
              f'<text class="lab" x="{xe:.1f}" y="{yr + 4:.1f}">Radar</text>')
    return (f'<svg class="chart" viewBox="0 0 {W} {H}" role="img" aria-label="Aircraft tracked over the last 24 hours">'
            f'{_y_axis(top, step)}{_hour_ticks(t0)}{"".join(areas)}{labels}{"".join(hits)}</svg>')


def queries_chart(per_hour):
    """Bars: adsb.lol queries in each of the last 24 hours (failed ones included)."""
    if not per_hour:
        return '<p class="empty">No queries yet.</p>'
    totals = [ok + bad for _, ok, bad in per_hour]
    top, step = _nice(max(max(totals), 1) * 1.05)
    y = lambda v: H - B - v / top * (H - T - B)
    t0 = per_hour[0][0]
    slot = (W - L - R) / len(per_hour)
    bars, ticks = [], []
    for i, ((t, ok, bad), n) in enumerate(zip(per_hour, totals)):
        x = L + i * slot + 1
        w = slot - 2                               # a 2 px gap between bars
        if n:
            yt, yb = y(n), y(0)
            rr = min(4, w / 2, yb - yt)
            bars.append(f'<path class="bar" d="M{x:.1f},{yb:.1f} V{yt + rr:.1f} Q{x:.1f},{yt:.1f} {x + rr:.1f},{yt:.1f} '
                        f'H{x + w - rr:.1f} Q{x + w:.1f},{yt:.1f} {x + w:.1f},{yt + rr:.1f} V{yb:.1f} Z"/>')
        tip = f"{_utc(t)}–{_utc(t + 3600)} UTC: {n} queries" + (f", {bad} failed" if bad else "")
        bars.append(f'<g class="hit"><rect x="{x:.1f}" y="{T}" width="{w:.1f}" height="{H - T - B}"/><title>{tip}</title></g>')
        if i % 3 == 0:
            ticks.append(f'<text class="tick" x="{x + w / 2:.1f}" y="{H - B + 18}" text-anchor="middle">{_utc(t)}</text>')
    return (f'<svg class="chart" viewBox="0 0 {W} {H}" role="img" aria-label="adsb.lol queries per hour, last 24 hours">'
            f'{_y_axis(top, step)}{"".join(ticks)}{"".join(bars)}</svg>')


def requests_chart(per_hour):
    """Stacked bars: traffic requests, and MSCLO requests above them, in each of the last 24 hours."""
    tot = [(sum(n for k, n in c.items() if group_of(k) == "traffic"), sum(n for k, n in c.items() if group_of(k) == "msclo"))
           for _, c in per_hour]
    if not any(a + b for a, b in tot):
        return '<p class="empty">No requests counted yet.</p>'
    top, step = _nice(max(a + b for a, b in tot) * 1.05)
    y = lambda v: H - B - v / top * (H - T - B)
    slot = (W - L - R) / len(per_hour)
    out, ticks = [], []

    def seg(x, w, v0, v1, cls, rounded):
        yb, yt = y(v0), y(v1)
        if v0 > 0:
            yb -= 1                                    # a 2 px surface gap between the two segments
        if v1 > v0 and v0 > 0:
            yt -= 1
        if yb - yt < 0.5:
            return ""
        rr = min(4, w / 2, yb - yt) if rounded else 0
        return (f'<path class="{cls}" d="M{x:.1f},{yb:.1f} V{yt + rr:.1f} Q{x:.1f},{yt:.1f} {x + rr:.1f},{yt:.1f} '
                f'H{x + w - rr:.1f} Q{x + w:.1f},{yt:.1f} {x + w:.1f},{yt + rr:.1f} V{yb:.1f} Z"/>')

    for i, ((t, _), (a, b)) in enumerate(zip(per_hour, tot)):
        x, w = L + i * slot + 1, slot - 2
        out.append(seg(x, w, 0, a, "s1", b == 0))
        if b:
            out.append(seg(x, w, a, a + b, "s2", True))
        out.append(f'<g class="hit"><rect x="{x:.1f}" y="{T}" width="{w:.1f}" height="{H - T - B}"/>'
                   f'<title>{_utc(t)}–{_utc(t + 3600)} UTC: {a:,} traffic, {b:,} MSCLO</title></g>')
        if i % 3 == 0:
            ticks.append(f'<text class="tick" x="{x + w / 2:.1f}" y="{H - B + 18}" text-anchor="middle">{_utc(t)}</text>')
    return (f'<svg class="chart" viewBox="0 0 {W} {H}" role="img" aria-label="Requests per hour, last 24 hours">'
            f'{_y_axis(top, step)}{"".join(ticks)}{"".join(out)}</svg>')


def requests_section(r):
    if not r:
        return ""
    rows = []
    for title, types in (("Traffic", TRAFFIC_TYPES), ("MSCLO", MSCLO_TYPES), ("Other", OTHER_TYPES)):
        rows.append(f'<tr class="grp"><th colspan="3">{title}</th></tr>')
        for k in types:
            rows.append(f'<tr><td>{_e(TYPE_NAMES[k])}</td><td class="num">{r["day"].get(k, 0):,}</td>'
                        f'<td class="num">{r["this_hour"].get(k, 0):,}</td></tr>')
    g = r["groups"]
    return ('<section><h2>Requests, last 24 hours</h2>'
            f'<p class="sub">{g["traffic"]:,} traffic and {g["msclo"]:,} MSCLO requests. Only the type of each request is counted, '
            'by the hour: nothing about who asked or where. Times UTC.</p>'
            '<div class="legend"><span class="key s1k"></span>Traffic<span class="key s2k"></span>MSCLO</div>'
            f'{requests_chart(r["per_hour"])}'
            '<table class="counts"><thead><tr><th>Request type</th><th class="num">Last 24 hours</th><th class="num">This hour</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></section>')


def _tile(label, value, sub=""):
    return f'<div class="tile"><div class="tl">{_e(label)}</div><div class="tv">{_e(value)}</div><div class="ts">{_e(sub)}</div></div>'


def _state(state):
    icon, label, cls = STATES.get(state, STATES["off"])
    return f'<span class="st {cls}"><span class="ic" aria-hidden="true">{icon}</span>{label}</span>'


def render(doc):
    now = doc["now"]
    f = doc.get("forecaster")
    m = doc.get("msclo") or {"products": []}
    feed = doc.get("feed") or {}
    parts = []
    # --- headline tiles
    tiles = []
    if f:
        ac, q = f["aircraft"], f["queries"]
        tiles.append(_tile("Aircraft tracked", f"{ac['tracked']:,}", f"{ac['adsb']:,} by ADS-B, {ac['radar']:,} by radar"))
        tiles.append(_tile("Aircraft served", f"{feed.get('aircraft') or 0:,}", f"feed {_age(feed.get('age_s'))} old"))
        tiles.append(_tile("adsb.lol queries, 24 h", f"{q['day']:,}", f"{q['failed']} failed" if q["failed"] else "none failed"))
        if it := f.get("adsbitalia"):
            tiles.append(_tile("ADSBItalia queries, 24 h", f"{it['day']:,}", (f"{it['failed']} failed" if it["failed"] else "none failed")
                               + ("" if it["working"] else ", not answering now")))
            if it.get("added") is not None:
                tiles.append(_tile("Added by ADSBItalia", f"{it['added']:,}", "aircraft not in adsb.lol's last answer"))
        lim = f"{q['today']:,} of {q['limit']:,}" if q["limit"] else f"{q['today']:,}"
        tiles.append(_tile("Used today (UTC)", lim, "daily quota resets 00:00 UTC"))
        if q["mode"] == "box":
            sub = f"average position age {q['position_age_s']:.0f} s" if q.get("position_age_s") is not None else "whole country per query"
            tiles.append(_tile("Query every", f"{_age(q['every_s'])}" if q["watched"] else "paused", sub if q["watched"] else "nobody is looking"))
        else:
            tiles.append(_tile("Polling", "circles", f"every {q['every_s']} s"))
    else:
        tiles.append(_tile("Forecaster", "no status", "status.json not found: is adsb_forecaster.py running?"))
    parts.append(f'<section class="tiles">{"".join(tiles)}</section>')
    if f and f.get("age_s", 0) > 300:
        parts.append(f'<p class="warn"><span class="st warning"><span class="ic">!</span>Behind</span> The forecaster last wrote its status {_age(f["age_s"])} ago.</p>')

    if f:
        # --- aircraft chart
        parts.append('<section><h2>Aircraft tracked, last 24 hours</h2>'
                     '<p class="sub">By the source of each aircraft\'s newest position. Hover for values. Times UTC.</p>'
                     '<div class="legend"><span class="key s1k"></span>ADS-B<span class="key s2k"></span>Radar (FAA SWIM)</div>'
                     f'{aircraft_chart(f.get("history") or [], now)}</section>')
        # --- queries chart
        q = f["queries"]
        parts.append('<section><h2>adsb.lol queries per hour, last 24 hours</h2>'
                     f'<p class="sub">{q["box"]:,} whole-country queries and {q["circle"]:,} circle queries. Times UTC.</p>'
                     f'{queries_chart(q.get("per_hour") or [])}')
        rows = []
        hist = f.get("history") or []
        for t, ok, bad in q.get("per_hour") or []:
            inside = [a + r for ht, a, r in hist if t <= ht < t + 3600]
            avg = f"{sum(inside) / len(inside):,.0f}" if inside else "–"
            rows.append(f'<tr><td>{_utc(t)}</td><td class="num">{avg}</td><td class="num">{ok + bad}</td><td class="num">{bad or ""}</td></tr>')
        parts.append('<details><summary>Show as a table</summary><table><thead><tr><th>Hour (UTC)</th><th class="num">Aircraft (average)</th>'
                     f'<th class="num">Queries</th><th class="num">Failed</th></tr></thead><tbody>{"".join(rows)}</tbody></table></details></section>')
        # --- error model
        rows = []
        for p, name in PHASE_NAMES.items():
            cells = []
            for mins in ("1", "5", "10", "15"):
                rms, n = (f["error_model"].get(p) or {}).get(mins, [None, 0])
                cells.append(f'<td class="num">{f"{rms:.2f} nm" if rms is not None else "–"}<span class="n">{n:,}</span></td>')
            rd = (f.get("radar") or {}).get(p) or {}
            radar = f'{rd["rms_nm"]:.2f} nm<span class="n">{rd["n"]:,}</span>' if rd.get("n") else "–"
            pooled = '<span class="n">from all phases</span>' if not rd.get("n") else ""
            dr = (f.get("error_dropped") or {}).get(p)
            skipped = f'{dr["speed"] + dr["sigma"]:,}' if dr else "–"
            rows.append(f'<tr><td>{name}</td>{"".join(cells)}<td class="num">{skipped}</td><td class="num">{radar}</td>'
                        f'<td class="num">{_age(rd.get("equivalent_age_s"))}{pooled}</td></tr>')
        ab = []
        for k, v in (f.get("ab") or {}).items():
            if v["n"]:
                verdict = "route-following on" if v["route_on"] else "route-following off: dead reckoning is better here"
                ab.append(f'<li>{"En route" if k == "enroute" else "Near airports"}: following the flight plan route '
                          f'{v["route_nm"]:.2f} nm, dead reckoning {v["dr_nm"]:.2f} nm ({v["n"]:,} forecasts), {verdict}.</li>')
        parts.append('<section><h2>Error model</h2>'
                     '<p class="sub">How far off a forecast is, by how long since the aircraft\'s last ADS-B fix (RMS, learned when '
                     'aircraft are seen again; small figures are samples). Skipped: samples left out as bad data, because '
                     'they need more speed than the type of aircraft has or are over 5 sigma off. Radar: how far SWIM radar fixes are from ADS-B fixes '
                     'at the same moment, and the ADS-B age that is as far off.</p>'
                     '<table><thead><tr><th>Flight phase</th><th class="num">1 min</th><th class="num">5 min</th><th class="num">10 min</th>'
                     f'<th class="num">15 min</th><th class="num">Skipped</th><th class="num">Radar error</th><th class="num">Radar worth</th></tr></thead><tbody>{"".join(rows)}</tbody></table>'
                     + (f'<ul class="ab">{"".join(ab)}</ul>' if ab else "") + '</section>')
    parts.append(requests_section(doc.get("requests")))
    # --- MSCLO
    rows = []
    for p in m["products"]:
        rows.append(f'<tr><td><span class="pn">{_e(p["name"])}</span><span class="about">{_e(p.get("about", ""))}</span></td>'
                    f'<td>{_state(p["state"])}</td><td class="num">{_utc(p.get("data_time"), "%d %b %H:%M") if p.get("data_time") else "–"}</td>'
                    f'<td class="num">{_age(p.get("age_s"))}</td><td class="num">{p["builds_24h"]:,}</td>'
                    f'<td class="num">{_size(p.get("size"))}</td><td>{_e(p.get("note", ""))}</td></tr>')
    started = m.get("started")
    parts.append('<section><h2>MSCLO products</h2>'
                 f'<p class="sub">Builds are counted from when the server started ({_utc(started, "%d %b %H:%M") if started else "–"} UTC), up to 24 hours. '
                 '"Idle": built only while someone is watching, and nobody is.</p>'
                 '<table><thead><tr><th>Product</th><th>Status</th><th class="num">Data time (UTC)</th><th class="num">Age</th>'
                 f'<th class="num">Builds, 24 h</th><th class="num">Size</th><th>Notes</th></tr></thead><tbody>{"".join(rows)}</tbody></table></section>')
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta http-equiv="refresh" content="60"><title>Forecaster and MSCLO status</title><link rel="stylesheet" href="/status.css">'
            '</head><body><main class="viz-root">'
            f'<header><h1>Forecaster and MSCLO status</h1><p class="sub">{_utc(now, "%d %b %Y %H:%M:%S")} UTC. Reloads every minute. '
            '<a href="/v2/status">JSON</a></p></header>'
            f'{"".join(parts)}</main></body></html>')


CSS = """
.viz-root{color-scheme:light;--surface-1:#ffffff;--page:#f9f9f9;--text-primary:#191919;--text-secondary:#666666;
 --grid:#e7e7e7;--axis:#c2c2c2;--border:rgba(11,11,11,0.10);--series-1:#257de0;--series-2:#f47230;
 --good:#0aac23;--good-text:#006c10;--warning:#fbb315;--critical:#dc3c3d;--hover:rgba(11,11,11,0.06)}
@media (prefers-color-scheme:dark){.viz-root{color-scheme:dark;--surface-1:#191919;--page:#0b0b0b;--text-primary:#efefef;
 --text-secondary:#9c9c9c;--grid:#303030;--axis:#474747;--border:rgba(255,255,255,0.10);--series-1:#338ced;--series-2:#e76624;
 --good-text:#53c556;--hover:rgba(255,255,255,0.08)}
 html,body{background:#0b0b0b}}
html,body{margin:0;background:#f9f9f9}
.viz-root{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--text-primary);background:var(--page);
 max-width:1040px;margin:0 auto;padding:24px 20px 48px;line-height:1.4}
h1{font-size:24px;margin:0 0 4px}h2{font-size:17px;margin:0 0 2px}
.sub{color:var(--text-secondary);font-size:13px;margin:0 0 12px}
a{color:var(--series-1)}
section{background:var(--surface-1);border:1px solid var(--border);border-radius:8px;padding:16px;margin:16px 0;overflow-x:auto}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;background:none;border:0;padding:0}
.tile{background:var(--surface-1);border:1px solid var(--border);border-radius:8px;padding:12px 14px}
.tl{font-size:13px;color:var(--text-secondary)}.tv{font-size:28px;font-weight:600;margin:2px 0}
.ts{font-size:12px;color:var(--text-secondary)}
.chart{width:100%;height:auto;display:block}
.chart .grid{stroke:var(--grid);stroke-width:1}.chart .axis{stroke:var(--axis);stroke-width:1}
.chart .tick{fill:var(--text-secondary);font-size:11px;font-variant-numeric:tabular-nums}
.chart .lab{fill:var(--text-primary);font-size:12px}
.chart .s1{fill:var(--series-1)}.chart .s2{fill:var(--series-2)}
.chart .gap{fill:none;stroke:var(--surface-1);stroke-width:2}
.chart .bar{fill:var(--series-1)}
.counts{margin-top:12px}.grp th{padding-top:12px;color:var(--text-primary);font-weight:600}
.chart .hit rect{fill:transparent}.chart .hit line{stroke:var(--text-secondary);stroke-width:1;opacity:0}
.chart .hit:hover rect{fill:var(--hover)}.chart .hit:hover line{opacity:1}
.legend{font-size:12px;color:var(--text-secondary);margin:0 0 6px;display:flex;align-items:center;gap:6px}
.key{display:inline-block;width:12px;height:12px;border-radius:3px;margin-left:8px}.key:first-child{margin-left:0}
.s1k{background:var(--series-1)}.s2k{background:var(--series-2)}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--grid);vertical-align:top}
th{color:var(--text-secondary);font-weight:500}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.n{display:block;font-size:11px;color:var(--text-secondary)}
.pn{display:block;font-weight:500}.about{display:block;font-size:12px;color:var(--text-secondary)}
details{margin-top:10px;font-size:13px}summary{cursor:pointer;color:var(--text-secondary)}
.st{display:inline-flex;align-items:center;gap:5px;white-space:nowrap}
.ic{display:inline-flex;align-items:center;justify-content:center;width:16px;height:16px;border-radius:50%;font-size:11px;
 font-weight:700;color:#ffffff}
.good .ic{background:var(--good)}.warning .ic{background:var(--warning);color:#0b0b0b}.critical .ic{background:var(--critical)}
.idle .ic{background:var(--axis);color:var(--text-primary)}
.warn{font-size:13px}.empty{color:var(--text-secondary);font-size:13px}
.ab{font-size:13px;color:var(--text-secondary);margin:10px 0 0;padding-left:18px}
@media (forced-colors:active){.chart .s2{fill:CanvasText}.chart .s1{fill:Highlight}}
"""
