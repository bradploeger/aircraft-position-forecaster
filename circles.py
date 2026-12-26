"""
Query circles shared by adsb_forecaster.py and feed_server.py, and the demand file that links them.

The forecaster polls adsb.lol one 250 NM circle at a time, from 21 circles that together cover the lower
48 (with the Florida Keys and the Channel Islands). They are placed so that no circle's edge crosses any
hub's 40 NM terminal area: each terminal area is wholly inside a circle or wholly outside it, so one
query always refreshes a hub's whole terminal area. (No layout of 19 or 20 circles meeting that rule was
found; 19 is the minimum without it.) The hubs are not queried separately.

The feed server notes which circle each traffic request falls in (for a request inside a hub's terminal
area, the circle that holds that whole area), and the forecaster only polls circles that people have
recently asked about.

Privacy: demand is recorded as a circle name and a time, never as coordinates. A circle is 500 NM
across, so this says far less than the 0.1-degree rule allows.
"""
from __future__ import annotations
import os, json, math, time, threading

COVERAGE_CENTERS = [
    (45.289, -121.138), (46.826, -113.263), (46.136, -104.194), (45.717, -96.131),
    (46.800, -89.200), (45.200, -71.200), (39.200, -120.000), (40.838, -111.882),
    (39.600, -102.800), (39.600, -93.600), (42.358, -85.238), (40.000, -77.200),
    (33.654, -116.016), (34.400, -108.400), (32.800, -104.400), (35.600, -97.200),
    (32.800, -90.400), (35.600, -85.200), (34.400, -80.400), (29.600, -97.200),
    (28.400, -82.800),
]
HUB_CENTERS = {
    "NYC": (40.70, -73.95), "CHI": (41.90, -87.80), "ATL": (33.64, -84.43),
    "DFW": (32.85, -97.00), "DEN": (39.86, -104.67), "LAX": (33.95, -118.20),
    "SFO": (37.62, -122.20), "SEA": (47.45, -122.31), "PHX": (33.43, -112.01),
    "LAS": (36.08, -115.15), "SFL": (26.00, -80.20), "MCO": (28.43, -81.31),
    "WAS": (38.95, -77.20), "BOS": (42.36, -71.01), "IAH": (29.99, -95.34),
    "MSP": (44.88, -93.22), "DTW": (42.22, -83.36), "CLT": (35.21, -80.95),
    "PHL": (39.87, -75.24),
}
TERMINAL_RADIUS_NM = 40
QUERY_RADIUS_NM = 250
LAYOUT = "21nc-2026-12"            # changes when the circles move; saved state for other layouts is discarded

# name -> (lat, lon): the query circles, C1..C21
CIRCLES = {f"C{i + 1}": c for i, c in enumerate(COVERAGE_CENTERS)}

DEMAND_WINDOW_S = 15 * 60     # a circle with no request for this long is not polled at all
DEMAND_TAU_S = 300.0          # request counts fade with this time constant
DEMAND_WRITE_S = 5.0          # feed server rewrites the demand file at most this often


def _dist_nm(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * 3440.065 * math.asin(math.sqrt(min(1.0, a)))


def _hub_circle(hub: str) -> str:
    """The circle that holds the hub's whole terminal area (the one centred nearest the hub, if several)."""
    la, lo = HUB_CENTERS[hub]
    inside = [k for k, c in CIRCLES.items() if _dist_nm(la, lo, *c) <= QUERY_RADIUS_NM - TERMINAL_RADIUS_NM]
    return min(inside or CIRCLES, key=lambda k: _dist_nm(la, lo, *CIRCLES[k]))


HUB_CIRCLE = {h: _hub_circle(h) for h in HUB_CENTERS}


def circle_for(lat: float, lon: float) -> str:
    """The query circle for a request: inside a hub's terminal area, the circle holding that whole area;
    otherwise the circle centred nearest the point (which always contains it)."""
    hub = min(HUB_CENTERS, key=lambda k: _dist_nm(lat, lon, *HUB_CENTERS[k]))
    if _dist_nm(lat, lon, *HUB_CENTERS[hub]) <= TERMINAL_RADIUS_NM:
        return HUB_CIRCLE[hub]
    return min(CIRCLES, key=lambda k: _dist_nm(lat, lon, *CIRCLES[k]))


class DemandRecorder:
    """Feed-server side: counts requests per circle (fading) and writes them to the demand file."""

    def __init__(self, path, clock=time.time):
        self.path, self.clock = path, clock
        self.lock = threading.Lock()
        self.weight: dict[str, float] = {}     # fading request count, as of self.at[name]
        self.at: dict[str, float] = {}         # time of the last request
        self.written = 0.0
        self.dirty = False

    def record(self, name: str, count: float = 1.0):
        now = self.clock()
        with self.lock:
            self._add(name, count, now)
            self.dirty = True
        self.flush()

    def record_all(self, names):
        """One request that could be anywhere: one count, shared evenly by every circle."""
        names = list(names)
        now = self.clock()
        with self.lock:
            for name in names:
                self._add(name, 1.0 / len(names), now)
            self.dirty = True
        self.flush()

    def _add(self, name, count, now):
        w = self.weight.get(name, 0.0) * math.exp(-(now - self.at.get(name, now)) / DEMAND_TAU_S)
        self.weight[name], self.at[name] = w + count, now

    def snapshot(self, now=None):
        now = self.clock() if now is None else now
        with self.lock:
            return {k: {"last": round(self.at[k], 1),
                        "weight": round(self.weight[k] * math.exp(-(now - self.at[k]) / DEMAND_TAU_S), 3)}
                    for k in self.weight if now - self.at[k] <= DEMAND_WINDOW_S}

    def flush(self, force=False):
        """Writes the file if anything changed and the last write is DEMAND_WRITE_S old (or force)."""
        now = self.clock()
        with self.lock:
            if not force and (not self.dirty or now - self.written < DEMAND_WRITE_S):
                return
            self.dirty, self.written = False, now
        doc = {"generated": now, "window_s": DEMAND_WINDOW_S, "tau_s": DEMAND_TAU_S, "circles": self.snapshot(now)}
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(doc, f, separators=(",", ":"))
            os.replace(tmp, self.path)
        except OSError:
            pass


def read_demand(path, now):
    """Forecaster side: {circle: current weight} for circles requested within the window, or None if
    the file can't be read. Weights fade from the time they were written to now."""
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    tau = float(doc.get("tau_s", DEMAND_TAU_S)) or DEMAND_TAU_S
    out = {}
    for k, v in (doc.get("circles") or {}).items():
        try:
            last, w = float(v["last"]), float(v["weight"])
        except (KeyError, TypeError, ValueError):
            continue
        if k in CIRCLES and now - last <= DEMAND_WINDOW_S:
            out[k] = w * math.exp(-max(0.0, now - float(doc.get("generated", now))) / tau)
    return out
