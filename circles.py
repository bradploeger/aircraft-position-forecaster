"""
Query circles shared by adsb_forecaster.py and feed_server.py, and the demand file that links them.

The forecaster polls adsb.lol one 250 NM circle at a time: 20 coverage circles that together cover the
lower 48, plus a terminal-area circle at each busy hub. The feed server notes which circle each traffic
request falls in, and the forecaster only polls circles that people have recently asked about.

Privacy: demand is recorded as a circle name and a time, never as coordinates. A coverage circle is
hundreds of miles across and a terminal circle 80 NM, so this says far less than the 0.1-degree rule allows.
"""
from __future__ import annotations
import os, json, math, time, threading

COVERAGE_CENTERS = [
    (46.699, -119.191), (40.726, -121.811), (35.753, -118.852), (47.809, -108.517),
    (41.429, -112.260), (34.450, -111.383), (42.727, -103.944), (38.365, -103.779),
    (32.569, -102.932), (47.604, -96.774), (41.962, -95.164), (35.673, -95.146),
    (29.781, -96.449), (32.587, -88.503), (44.641, -87.458), (39.511, -86.534),
    (40.185, -78.047), (34.723, -80.351), (28.024, -82.136), (43.908, -71.407),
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

# name -> (lat, lon): coverage circles are C1..C20
CIRCLES = {f"C{i + 1}": c for i, c in enumerate(COVERAGE_CENTERS)}
CIRCLES.update(HUB_CENTERS)

DEMAND_WINDOW_S = 15 * 60     # a circle with no request for this long is not polled at all
DEMAND_TAU_S = 300.0          # request counts fade with this time constant
DEMAND_WRITE_S = 5.0          # feed server rewrites the demand file at most this often


def _dist_nm(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * 3440.065 * math.asin(math.sqrt(min(1.0, a)))


def circle_for(lat: float, lon: float) -> str:
    """The terminal-area circle a point is inside (the nearest hub if more than one), else the nearest coverage circle."""
    hub = min(HUB_CENTERS, key=lambda k: _dist_nm(lat, lon, *HUB_CENTERS[k]))
    if _dist_nm(lat, lon, *HUB_CENTERS[hub]) <= TERMINAL_RADIUS_NM:
        return hub
    return min((k for k in CIRCLES if k[0] == "C" and k[1:].isdigit()), key=lambda k: _dist_nm(lat, lon, *CIRCLES[k]))


class DemandRecorder:
    """Feed-server side: counts requests per circle (fading) and writes them to the demand file."""

    def __init__(self, path, clock=time.time):
        self.path, self.clock = path, clock
        self.lock = threading.Lock()
        self.weight: dict[str, float] = {}     # fading request count, as of self.at[name]
        self.at: dict[str, float] = {}         # time of the last request
        self.written = 0.0
        self.dirty = False

    def record(self, name: str):
        now = self.clock()
        with self.lock:
            w = self.weight.get(name, 0.0) * math.exp(-(now - self.at.get(name, now)) / DEMAND_TAU_S)
            self.weight[name], self.at[name] = w + 1.0, now
            self.dirty = True
        self.flush()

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
