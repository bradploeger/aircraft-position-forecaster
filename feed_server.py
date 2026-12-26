#!/usr/bin/env python3
"""
Traffic feed web service for SkyTag and the Airspace 3D viewer.

Reads feed.npz (or the older feed.json) written by adsb_forecaster.py (ADS-B + SWIM forecasts, LADD aircraft
already removed) and serves it over HTTP in the same JSON shape as the adsb.lol /
ADSBExchange v2 API, so existing clients only need a new base URL.

Forecasts come only from FAA data. An aircraft following its FAA (SWIM) flight-plan route
gets "type": "forecast": its position for the moment of the request (or ?lead= seconds
later, up to 15 min) along that route, and with ?path=1 its forecast path. Every other
aircraft gets "type": "observed": its last real position, with "seen_pos" giving how old
that is (at most 2 min), no path and no forecast block. Nothing is dead-reckoned.
"dep" and "arr" are the departure and arrival airports from the FAA flight plan, as filed
(KLGA, LGA, 1N7); each is left out when unknown.

Endpoints (all GET, JSON, CORS enabled, gzip when accepted)
  /v2/lat/{lat}/lon/{lon}/dist/{nm}     aircraft within nm (max 250) of a point
  /v2/point/{lat}/{lon}/{nm}            same, short form
  /v2/box/{south}/{north}/{west}/{east} aircraft inside a lat/lon box
  /v2/all                               every aircraft (lower 48)
  /v2/hex/{hex}  /v2/callsign/{cs}  /v2/reg/{reg}
  /v2/clouds/{lat}/{lon}/{nm}           airport cloud reports within nm (max 100) of a point, from the National Weather
                                        Service: {"stations": [{id, lat, lon, elev_ft, t, layers: [[cover, ft above
                                        the airport], ...], vis_sm}]}; no layers = clear.
                                        vis_sm = visibility in statute miles, 10 = 10 or more. Still answers when traffic is down.
                                        Adds "sat": live cloud cover by height band from GOES-East (see satclouds.py)
  /v2/storms/{lat}/{lon}/{nm}           3D weather radar around a point (max 150 nm), binary: see storms.py. 503 with
                                        {"loading": true} while the first scan downloads (about 20 s); ask again then
  /v2/storms/us                         the same for the whole lower 48, coarser (0.1 degree cells)
  /v2/clouds/us                         3D clouds and rain for the whole lower 48 (0.1 degree, 0.5 km layers), binary:
                                        see cloud3d.py. GOES-East/West cloud layers, airport cloud bases and MRMS radar,
                                        rebuilt every 5 minutes. 503 while the first picture is being built
  /v2/clouds/3d/{lat}/{lon}/{nm}        the same around a point (max 150 nm)
  /v2/clouds/us/frames                  the loop: the last eight hours of /v2/clouds/us pictures ({"frames": [{id, time, radar}]}),
                                        and how the weather is moving ("motion"), for playback and a short forecast
  /v2/clouds/us/at/{id}                 one picture from the loop (id like 20261225T1931Z), binary like /v2/clouds/us
  /v2/maps/us/{name}                    national surface maps from airport reports, rebuilt every 30 minutes, binary:
                                        see maps.py. name: temp, temp-elevation, feels-like, dew-point,
                                        humidity, feel, hug, pressure, wind, and winds-aloft (from the GFS model
                                        every 6 hours: wind and temperature at seven levels, see aloft.py).
                                        503 until the first maps are built
  /health                               feed age and counts (for monitoring)
  /status                               status page for the forecaster and MSCLO (HTML, see status.py); /v2/status
                                        the same as JSON
Query parameters
  lead=SECONDS   positions this far ahead of now (0-900, default 0)
  path=1         include each aircraft's remaining forecast path
                 [[seconds_from_now, lat, lon, alt_ft, expected_error_nm], ...], up to 30 min ahead.
                 forecast.arrive_s = seconds until it should have landed, if known

Privacy (SkyTag requirement: no user location finer than 0.1 deg is ever stored or
logged): query coordinates are rounded to 0.1 deg (box edges rounded outward) as soon
as the URL is parsed, the search radius is padded so nothing near the user is missed,
and this server writes no access log at all. Configure nginx with access_log off for
these paths too (see the deployment notes). Distances ("dst"/"dir") are measured from
the rounded point; clients should compute exact geometry from their own position.

SkyTag requests carry header X-SkyTag-Auth: v1.<code>, where code is an 8-digit TOTP (RFC 6238:
HMAC-SHA1, 30 s steps) of a secret every copy of the app shares, so the code identifies no one. With
SKYTAG_AUTH_SECRETS set ("v1=<hex secret>[,v2=...]"), only requests with a valid code count as demand;
everyone still gets an answer. Without it, every request counts.

Demand: each /v2/point, /v2/lat and /v2/box request adds one count to the circle its (rounded) centre
falls in, and those counts go to demand.json, which tells adsb_forecaster.py where to poll. Only the
circle's name and the time are kept. /v2/all and the hex/callsign/reg lookups carry no location and
count for nothing.

Run:  python3 feed_server.py --feed feed.npz --port 8090
Requires: Python 3.9+, numpy, Pillow
"""
from __future__ import annotations
import os, re, hmac, json, math, time, gzip, hashlib, logging, argparse, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs
import numpy as np

from circles import circle_for, DemandRecorder
import status
from clouds import Clouds, MAX_RADIUS_NM as CLOUDS_MAX_NM
from satclouds import SatClouds, h5py
try:
    from storms import Storms
except ImportError:             # Pillow isn't installed: everything else still works
    Storms = None
try:
    from cloud3d import Cloud3D
except ImportError:             # h5py isn't installed: everything else still works
    Cloud3D = None

EARTH_NM = 3440.065
PRIVACY_ROUND_DEG = 0.1
ROUND_PAD_NM = 4.5          # half-diagonal of a 0.1 deg cell, so rounding never drops nearby traffic
MAX_RADIUS_NM = 250
MAX_LEAD_S = 900
STALE_WARN_S = 60           # feed older than this -> "stale": true
STALE_FAIL_S = 900          # feed older than this -> 503
CACHE_TTL_S = 1.0           # identical requests within this window share one response
CACHE_MAX = 4000
ARRIVED_GRACE_S = 120        # keep a flight this long after its forecast arrival, then drop it
OBSERVED_MAX_S = 120         # aircraft without FAA route data: shown at their last real position this long
AUTH_HEADER = "X-SkyTag-Auth"
AUTH_STEP_S = 30             # TOTP time step
AUTH_DIGITS = 8
AUTH_DRIFT_STEPS = 1         # accept one step either side for phone clock drift


# ----------------------------------------------------------------------------- SkyTag request signing
def load_auth_secrets(value=None):
    """SKYTAG_AUTH_SECRETS="v1=<hex>,v2=<hex>" -> {"v1": bytes, ...}. Bad entries are skipped."""
    value = os.environ.get("SKYTAG_AUTH_SECRETS", "") if value is None else value
    out = {}
    for part in value.split(","):
        ver, _, hexkey = part.strip().partition("=")
        try:
            key = bytes.fromhex(hexkey.strip())
        except ValueError:
            continue
        if ver.strip() and len(key) >= 16:
            out[ver.strip()] = key
    return out


def totp(secret: bytes, step: int, digits: int = AUTH_DIGITS) -> str:
    """RFC 6238 TOTP (HMAC-SHA1, dynamic truncation) for one 30 s step."""
    h = hmac.new(secret, step.to_bytes(8, "big"), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    n = int.from_bytes(h[o:o + 4], "big") & 0x7FFFFFFF
    return str(n % 10 ** digits).zfill(digits)


def check_auth(header, secrets, now=None) -> bool:
    """True if header is a valid TOTP for the current 30 s step (or one either side, for clock drift)."""
    if not header or not secrets:
        return False
    version, _, code = header.strip().partition(".")
    secret = secrets.get(version)
    if secret is None or len(code) != AUTH_DIGITS or not code.isdigit():
        return False
    step = int((time.time() if now is None else now) // AUTH_STEP_S)
    return any(hmac.compare_digest(code, totp(secret, step + d))
               for d in range(-AUTH_DRIFT_STEPS, AUTH_DRIFT_STEPS + 1))


# ----------------------------------------------------------------------------- feed
class Feed:
    """Loads the feed (feed.npz or feed.json) when it changes and answers position queries."""

    def __init__(self, path):
        # feed.npz (arrays, what adsb_forecaster.py writes now) or feed.json (older): given either name,
        # whichever of the two was written most recently is used
        root, ext = os.path.splitext(path)
        self.paths = [path] + [root + e for e in (".npz", ".json") if e != ext]
        self.path = path
        self.mtime = None
        self.lock = threading.Lock()
        self.gen = 0.0
        self.n = 0
        self.leads = np.zeros(1)
        self.max_stale = 900
        self.path_max = 0.0
        self.attribution = ""
        self.meta = []
        self.lat = self.lon = self.alt = self.sig = np.zeros((0, 1))
        self.age = self.gs = self.trk = self.vr = np.zeros(0)
        self.ground = np.zeros(0, bool)
        self.fc = np.zeros(0, bool)
        self.observed_max = OBSERVED_MAX_S
        self.arrive = np.zeros(0)
        self.by_hex, self.by_call, self.by_reg = {}, {}, {}

    def refresh(self):
        best = None
        for p in self.paths:
            try:
                m = os.stat(p).st_mtime
            except OSError:
                continue
            if best is None or m > best[1]:
                best = (p, m)
        if best is None:
            return
        path, m = best
        if m == self.mtime and path == self.path:
            return
        cols = None
        try:
            if path.endswith(".npz"):
                with np.load(path) as z:
                    doc = json.loads(z["head"].tobytes())
                    P, S = z["P"], z["S"]
                    cols = {k: z[k] for k in ("age", "gs", "track", "vr", "ground", "fc", "arrive") if k in z.files}
                meta = doc.get("aircraft", [])
                leads = np.array(doc.get("leads", [0]), float)
                L = len(leads)
                if P.shape != (len(meta), L, 3):
                    return
            else:
                with open(path) as f:
                    doc = json.load(f)
                ac = doc.get("aircraft", [])
                leads = np.array(doc.get("leads", [0]), float)
                L = len(leads)
                ac = [a for a in ac if len(a.get("p", [])) == L]
                P = np.array([a["p"] for a in ac], float).reshape(len(ac), L, 3)
                S = np.array([a.get("s", [0] * L) for a in ac], float).reshape(len(ac), L)
                meta = [{k: v for k, v in a.items() if k not in ("p", "s")} for a in ac]
        except (OSError, ValueError, KeyError, EOFError):
            return                         # writer is mid-replace; try again next request
        self.path = path
        by_hex = {a["hex"]: i for i, a in enumerate(meta) if a.get("hex")}
        by_call = {a["flight"].strip().upper(): i for i, a in enumerate(meta) if a.get("flight")}
        by_reg = {a["r"].upper(): i for i, a in enumerate(meta) if a.get("r")}
        with self.lock:
            self.mtime = m
            self.gen = float(doc.get("generated", m))
            self.leads, self.max_stale = leads, float(doc.get("max_stale", 900))
            self.path_max = float(doc.get("path_max", 0))
            self.attribution = doc.get("attribution", "")
            self.meta, self.n = meta, len(meta)
            self.lat, self.lon, self.alt, self.sig = P[:, :, 0], P[:, :, 1], P[:, :, 2], S
            if cols is not None and len(cols) == 7:            # feed.npz carries these as arrays already
                self.age, self.gs, self.trk, self.vr = cols["age"], cols["gs"], cols["track"], cols["vr"]
                self.ground, self.fc, self.arrive = cols["ground"], cols["fc"], cols["arrive"]
            else:
                self.age = np.array([a.get("age", 0) for a in meta], float)
                self.gs = np.array([a.get("gs") or 0 for a in meta], float)
                self.trk = np.array([a.get("track") or 0 for a in meta], float)
                self.vr = np.array([a.get("vr") or 0 for a in meta], float)
                self.ground = np.array([bool(a.get("ground")) for a in meta])
                # "fc" (forecast from FAA route data) is new; a feed written before it is treated as all-forecast
                self.fc = np.array([bool(a.get("fc", True)) for a in meta])
                self.arrive = np.array([a["arrive"] if a.get("arrive") is not None else np.inf for a in meta], float)
            self.observed_max = float(doc.get("observed_max", OBSERVED_MAX_S))
            self.by_hex, self.by_call, self.by_reg = by_hex, by_call, by_reg

    def at(self, dt):
        """Interpolated (lat, lon, alt, sigma, valid) for every aircraft dt seconds after 'generated'."""
        lv = self.leads
        dt = float(min(max(dt, lv[0]), lv[-1]))
        j = int(np.clip(np.searchsorted(lv, dt, side="right") - 1, 0, len(lv) - 2)) if len(lv) > 1 else 0
        if len(lv) == 1:
            f = 0.0
            a = b = 0
        else:
            a, b = j, j + 1
            f = (dt - lv[a]) / (lv[b] - lv[a])
        lerp = lambda X: X[:, a] + (X[:, b] - X[:, a]) * f
        valid = (self.age + dt <= self.max_stale) & (dt <= self.arrive + ARRIVED_GRACE_S)
        valid &= self.fc | (self.age + dt <= self.observed_max)
        return lerp(self.lat), lerp(self.lon), lerp(self.alt), lerp(self.sig), valid


# ----------------------------------------------------------------------------- geometry
def dist_dir(lat0, lon0, lat, lon):
    p1, p2 = math.radians(lat0), np.radians(lat)
    dl = np.radians(lon - lon0)
    a = np.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    d = 2 * EARTH_NM * np.arcsin(np.sqrt(np.clip(a, 0, 1)))
    y = np.sin(dl) * np.cos(p2)
    x = math.cos(p1) * np.sin(p2) - math.sin(p1) * np.cos(p2) * np.cos(dl)
    return d, np.degrees(np.arctan2(y, x)) % 360


def round_coord(v):
    return round(round(float(v) / PRIVACY_ROUND_DEG) * PRIVACY_ROUND_DEG, 1)


# ----------------------------------------------------------------------------- responses
def build(feed: Feed, sel, lead, want_path, center=None):
    """sel(lat, lon, alt, valid) -> boolean mask. Returns adsb.lol-style document."""
    t0 = time.time()
    with feed.lock:
        dt = t0 - feed.gen + lead
        lat, lon, alt, sig, valid = feed.at(dt)
        mask = valid & sel(lat, lon)
        idx = np.nonzero(mask)[0]
        if center is not None and len(idx):
            dst, dirn = dist_dir(center[0], center[1], lat[idx], lon[idx])
            order = np.argsort(dst)
            idx, dst, dirn = idx[order], dst[order], dirn[order]
        ac = []
        for k, i in enumerate(idx):
            m = feed.meta[i]
            fc = bool(feed.fc[i])
            # observed aircraft: seen_pos is the true age of the position now (lead doesn't move them)
            seen = float(feed.age[i] + max(dt if fc else t0 - feed.gen, 0))
            rec = {"hex": m.get("hex"), "type": "forecast" if fc else "observed", "flight": m.get("flight"),
                   "r": m.get("r"), "t": m.get("t"), "desc": m.get("desc"), "ownOp": m.get("ownOp"),
                   "squawk": m.get("squawk"), "category": m.get("category"), "emergency": m.get("emergency"),
                   "lat": round(float(lat[i]), 5), "lon": round(float(lon[i]), 5),
                   "alt_baro": "ground" if feed.ground[i] else int(alt[i]),
                   "dep": m.get("dep"), "arr": m.get("arr"),
                   "gs": m.get("gs"), "track": m.get("track"), "baro_rate": m.get("vr"),
                   "seen_pos": round(seen, 1), "seen": round(seen, 1),
                   "forecast": {"sigma_nm": round(float(sig[i]), 2), "phase": m.get("phase"),
                                "route": m.get("route"), "lead_s": lead} if fc else None}
            if m.get("flags"):
                rec["flags"] = m["flags"]
            if center is not None:
                rec["dst"] = round(float(dst[k]), 2)
                rec["dir"] = round(float(dirn[k]), 1)
            if want_path and fc:
                pts = []
                for j, ld in enumerate(feed.leads):
                    rel = ld - (t0 - feed.gen)
                    if rel >= 0 and (ld <= feed.path_max or feed.age[i] + ld <= feed.max_stale) and ld <= feed.arrive[i] + ARRIVED_GRACE_S:
                        pts.append([round(float(rel), 1), float(feed.lat[i, j]), float(feed.lon[i, j]),
                                    int(feed.alt[i, j]), round(float(feed.sig[i, j]), 2)])
                rec["path"] = pts
                if np.isfinite(feed.arrive[i]):
                    rec["forecast"]["arrive_s"] = round(float(feed.arrive[i] - (t0 - feed.gen)), 1)
            ac.append({k2: v for k2, v in rec.items() if v is not None})
        age = t0 - feed.gen
        attribution = feed.attribution
    now_ms = int(t0 * 1000)
    doc = {"ac": ac, "msg": "No error", "now": now_ms, "total": len(ac), "ctime": now_ms,
           "ptime": int((time.time() - t0) * 1000), "feed_age_s": round(age, 1),
           "attribution": attribution}
    if age > STALE_WARN_S:
        doc["stale"] = True
    return doc


# ----------------------------------------------------------------------------- HTTP
NUM = r"(-?\d+(?:\.\d+)?)"
ROUTES = [
    (re.compile(rf"^/v2/lat/{NUM}/lon/{NUM}/dist/{NUM}/?$"), "point"),
    (re.compile(rf"^/v2/point/{NUM}/{NUM}/{NUM}/?$"), "point"),
    (re.compile(rf"^/v2/box/{NUM}/{NUM}/{NUM}/{NUM}/?$"), "box"),
    (re.compile(rf"^/v2/clouds/{NUM}/{NUM}/{NUM}/?$"), "clouds"),
    (re.compile(r"^/v2/clouds/us/?$"), "cloud3d"),
    (re.compile(r"^/v2/clouds/us/frames/?$"), "frames"),
    (re.compile(r"^/v2/clouds/us/at/(\d{8}T\d{4}Z)/?$"), "frame"),
    (re.compile(rf"^/v2/clouds/3d/{NUM}/{NUM}/{NUM}/?$"), "cloud3d"),
    (re.compile(r"^/v2/storms/us/?$"), "storms"),
    (re.compile(r"^/v2/maps/us/([a-z\-]+)/?$"), "maps"),
    (re.compile(rf"^/v2/storms/{NUM}/{NUM}/{NUM}/?$"), "storms"),
    (re.compile(r"^/v2/all/?$"), "all"),
    (re.compile(r"^/v2/hex/([0-9a-fA-F,]{6,})/?$"), "hex"),
    (re.compile(r"^/v2/callsign/([A-Za-z0-9,]{2,})/?$"), "callsign"),
    (re.compile(r"^/v2/reg/([A-Za-z0-9\-,]{2,})/?$"), "reg"),
    (re.compile(r"^/health/?$"), "health"),
    (re.compile(r"^/v2/status/?$"), "status"),
    (re.compile(r"^/status/?$"), "statuspage"),
    (re.compile(r"^/status\.css$"), "statuscss"),
]


class Handler(BaseHTTPRequestHandler):
    server_version = "TrafficFeed/1.0"
    feed: Feed = None
    demand: DemandRecorder = None
    clouds: Clouds = None
    sat: SatClouds = None
    storms = None
    cloud3d = None
    maps = None
    aloft = None
    publisher = None
    watch: status.ProductWatch = None
    status_path = None                      # status.json written by adsb_forecaster.py
    auth: dict = {}                         # version -> secret; empty = count every request as demand
    cache: dict = {}
    cache_lock = threading.Lock()

    def log_message(self, fmt, *args):      # privacy: no access log, ever
        pass

    def log_error(self, fmt, *args):
        pass

    def _send(self, code, doc=None, body=None, max_age=2):
        if body is None:
            body = json.dumps(doc, separators=(",", ":")).encode()
        gz = "gzip" in (self.headers.get("Accept-Encoding") or "")
        if gz:
            body = gzip.compress(body, 5)
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", f"public, max-age={max_age}" if code == 200 else "no-store")
        if gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_storms(self, gz, max_age=60):
        plain = "gzip" not in (self.headers.get("Accept-Encoding") or "")
        body = gzip.decompress(gz) if plain else gz
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", f"public, max-age={max_age}")
        if not plain:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_GET(self):
        try:
            self._get()
        except Exception as e:                      # never echo the URL (it may hold a location)
            logging.error("request failed: %s", type(e).__name__)
            self._send(500, {"msg": "internal error"})

    def _get(self):
        u = urlsplit(self.path)
        q = parse_qs(u.query)
        feed = self.feed
        feed.refresh()
        try:
            lead = float(q.get("lead", ["0"])[0])
        except ValueError:
            return self._send(400, {"msg": "lead must be a number of seconds"})
        lead = float(min(max(lead, 0), MAX_LEAD_S))
        want_path = q.get("path", ["0"])[0] in ("1", "true", "yes")
        for rx, kind in ROUTES:
            m = rx.match(u.path)
            if m:
                break
        else:
            return self._send(404, {"msg": "unknown endpoint; see https://github.com/bradploeger/aircraft-position-forecaster/blob/main/docs/API.md"})

        if kind in ("status", "statuspage", "statuscss"):
            return self._status(kind, feed)
        if kind == "health":
            age = time.time() - feed.gen if feed.gen else None
            return self._send(200 if age is not None and age < STALE_FAIL_S else 503,
                              {"aircraft": feed.n, "feed_age_s": None if age is None else round(age, 1),
                               "leads": feed.leads.tolist()}, max_age=0)
        if kind == "clouds":
            lat, lon, r = (float(x) for x in m.groups())
            if not (-90 <= lat <= 90 and -180 <= lon <= 180) or r <= 0:
                return self._send(400, {"msg": "bad coordinates"})
            if self.clouds is None or not self.clouds.loaded:
                return self._send(503, {"msg": "no cloud reports yet"}, max_age=0)
            # Rounded like every other location, and not counted as demand
            lat, lon, r = round_coord(lat), round_coord(lon), min(r, CLOUDS_MAX_NM) + ROUND_PAD_NM
            doc = {"stations": self.clouds.near(lat, lon, r), "now": int(time.time()), "attribution": "NOAA/NWS Aviation Weather Center"}
            scan = self.sat.current() if self.sat else None
            sat = scan.area(lat, lon, r) if scan else None
            if sat:
                doc["sat"] = sat
            return self._send(200, doc, max_age=60)
        if kind == "cloud3d":
            lat, lon, r = (float(x) for x in m.groups() or (0, 0, 1))
            if not (-90 <= lat <= 90 and -180 <= lon <= 180) or r <= 0:
                return self._send(400, {"msg": "bad coordinates"})
            if self.cloud3d is None:
                return self._send(503, {"msg": "3D clouds are turned off on this server"}, max_age=0)
            vol = self.cloud3d.current()
            if vol is None:
                return self._send(503, {"msg": "satellite data unavailable"} if self.cloud3d.error else {"msg": "building the first picture", "loading": True}, max_age=0)
            # Rounded like every other location, and not counted as demand
            body = vol.us if not m.groups() else self.cloud3d.answer(vol, round_coord(lat), round_coord(lon), min(r, 150))
            return self._send_storms(body) if body else self._send(404, {"msg": "outside the cloud picture (lower 48)"})
        if kind in ("frames", "frame"):
            if self.cloud3d is None:
                return self._send(503, {"msg": "3D clouds are turned off on this server"}, max_age=0)
            if kind == "frames":
                return self._send(200, self.cloud3d.frames_doc(), max_age=30)
            body = self.cloud3d.frame(m.group(1))
            # A past picture never changes, so it can be kept a long time
            return self._send_storms(body, max_age=86400) if body else self._send(404, {"msg": "that picture isn't in the loop (it keeps eight hours)"})
        if kind == "maps":
            from maps import NAMES
            if m.group(1) == "winds-aloft":
                if self.aloft is None:
                    return self._send(503, {"msg": "winds aloft are turned off on this server"}, max_age=0)
                if self.aloft.gz is None:
                    return self._send(503, {"msg": "downloading the first model run", "loading": True}, max_age=0)
                return self._send_storms(self.aloft.gz, max_age=300)
            if m.group(1) not in NAMES:
                return self._send(404, {"msg": "no such map; try " + ", ".join(NAMES + ("winds-aloft",))})
            if self.maps is None:
                return self._send(503, {"msg": "the surface maps are turned off on this server"}, max_age=0)
            gz = self.maps.gz.get(m.group(1))
            if gz is None:
                return self._send(503, {"msg": "building the first maps", "loading": True}, max_age=0)
            return self._send_storms(gz, max_age=300)
        if kind == "storms":
            lat, lon, r = (float(x) for x in m.groups() or (0, 0, 1))
            if not (-90 <= lat <= 90 and -180 <= lon <= 180) or r <= 0:
                return self._send(400, {"msg": "bad coordinates"})
            if self.storms is None:
                return self._send(503, {"msg": "storms are turned off on this server"}, max_age=0)
            scan = self.storms.current()
            if scan is None:
                return self._send(503, {"msg": "radar unavailable"} if self.storms.error else {"msg": "loading the latest scan", "loading": True}, max_age=0)
            # Rounded like every other location, and not counted as demand
            body = scan.us if not m.groups() else self.storms.answer(scan, round_coord(lat), round_coord(lon), r)
            return self._send_storms(body) if body else self._send(404, {"msg": "outside the radar mosaic (lower 48)"})
        if not feed.gen or time.time() - feed.gen > STALE_FAIL_S:
            return self._send(503, {"msg": "traffic feed unavailable"}, max_age=0)

        # Build a cache key from the *privacy-rounded* request only.
        center = None
        if kind == "point":
            lat, lon, r = (float(x) for x in m.groups())
            if not (-90 <= lat <= 90 and -180 <= lon <= 180) or r <= 0:
                return self._send(400, {"msg": "bad coordinates"})
            lat, lon = round_coord(lat), round_coord(lon)          # privacy rounding, immediately
            r = min(r, MAX_RADIUS_NM)
            rp = r + ROUND_PAD_NM
            center = (lat, lon)
            self._wanted(lat, lon)
            key = ("p", lat, lon, round(r, 1))
            sel = lambda la, lo: dist_dir(lat, lon, la, lo)[0] <= rp
        elif kind == "box":
            s_, n_, w_, e_ = (float(x) for x in m.groups())
            step = PRIVACY_ROUND_DEG
            s_, w_ = math.floor(s_ / step) * step, math.floor(w_ / step) * step
            n_, e_ = math.ceil(n_ / step) * step, math.ceil(e_ / step) * step
            if s_ >= n_ or w_ >= e_:
                return self._send(400, {"msg": "box must be south/north/west/east with south<north, west<east"})
            self._wanted((s_ + n_) / 2, (w_ + e_) / 2)
            key = ("b", round(s_, 1), round(n_, 1), round(w_, 1), round(e_, 1))
            sel = lambda la, lo: (la >= s_) & (la <= n_) & (lo >= w_) & (lo <= e_)
        elif kind == "all":
            key = ("a",)
            sel = lambda la, lo: np.ones(len(la), bool)
        else:
            vals = [v.strip().upper() for v in m.group(1).split(",") if v.strip()][:100]
            index = {"hex": feed.by_hex, "callsign": feed.by_call, "reg": feed.by_reg}[kind]
            if kind == "hex":
                vals = [v.lower() for v in vals]
            want = {index[v] for v in vals if v in index}
            key = (kind, tuple(sorted(vals)))
            sel = lambda la, lo: np.isin(np.arange(len(la)), list(want))

        ckey = key + (round(lead), want_path, int(time.time() / CACHE_TTL_S), feed.mtime)
        with self.cache_lock:
            hit = self.cache.get(ckey)
        if hit is None:
            hit = json.dumps(build(feed, sel, lead, want_path, center), separators=(",", ":")).encode()
            with self.cache_lock:
                if len(self.cache) > CACHE_MAX:
                    self.cache.clear()
                self.cache[ckey] = hit
        return self._send(200, body=hit)


    def _status(self, kind, feed):
        if kind == "statuscss":
            return self._text(status.CSS, "text/css; charset=utf-8", 3600)
        now = time.time()
        doc = status.status_doc(status.read_forecaster(self.status_path, now) if self.status_path else None,
                                self.watch.doc() if self.watch else None, feed.n,
                                now - feed.gen if feed.gen else None, now)
        if kind == "status":
            return self._send(200, doc, max_age=30)
        return self._text(status.render(doc), "text/html; charset=utf-8", 30)

    def _text(self, text, ctype, max_age):
        body = text.encode()
        gz = "gzip" in (self.headers.get("Accept-Encoding") or "")
        if gz:
            body = gzip.compress(body, 5)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", f"public, max-age={max_age}")
        if gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _wanted(self, lat, lon):
        if self.demand is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return
        # Only SkyTag decides where adsb.lol is queried: unsigned requests are answered but not counted.
        # The header is checked and dropped; it is never stored or logged.
        if self.auth and not check_auth(self.headers.get(AUTH_HEADER), self.auth):
            return
        self.demand.record(circle_for(lat, lon))


def _flush_loop(rec):
    while True:                      # keeps fading weights current while requests are few
        time.sleep(30)
        rec.flush(force=True)


def _keep_publishing(cloud3d, storms):
    while True:
        if cloud3d is not None:
            cloud3d.current()               # also keeps the radar going
        elif storms is not None:
            storms.current()
        time.sleep(60)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--feed", default="feed.npz", help="feed file written by adsb_forecaster.py (feed.npz, or the older "
                    "feed.json; whichever of the two is newer is read)")
    ap.add_argument("--host", default="127.0.0.1", help="bind address (keep 127.0.0.1 behind nginx)")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--demand", default=None,
                    help="where to write the demand file for adsb_forecaster.py (default: demand.json beside the "
                         "feed file; empty string = don't record demand)")
    ap.add_argument("--status", default=None,
                    help="status.json written by adsb_forecaster.py, for /status (default: beside the feed file)")
    ap.add_argument("--no-clouds", dest="clouds", action="store_false", help="don't fetch airport cloud reports")
    ap.add_argument("--no-sat", dest="sat", action="store_false", help="don't add GOES satellite cloud cover to cloud reports")
    ap.add_argument("--no-storms", dest="storms", action="store_false", help="don't serve 3D weather radar")
    ap.add_argument("--no-cloud3d", dest="cloud3d", action="store_false", help="don't serve 3D clouds (/v2/clouds/us)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    Handler.feed = Feed(args.feed)
    Handler.feed.refresh()
    Handler.auth = load_auth_secrets()
    if Handler.auth:
        logging.info("demand: only SkyTag requests (valid TOTP) count (keys: %s)", ", ".join(sorted(Handler.auth)))
    else:
        logging.warning("SKYTAG_AUTH_SECRETS not set: every request counts as demand")
    dpath = os.path.join(os.path.dirname(os.path.abspath(args.feed)), "demand.json") if args.demand is None else args.demand
    if dpath:
        Handler.demand = DemandRecorder(dpath)
        Handler.demand.flush(force=True)
        threading.Thread(target=_flush_loop, args=(Handler.demand,), daemon=True).start()
    if args.clouds:
        Handler.clouds = Clouds().start()
        if args.sat and h5py:
            Handler.sat = SatClouds().start()
        elif args.sat:
            logging.warning("satellite clouds: off, because h5py isn't installed (pip install -r requirements.txt)")
    from objstore import Store
    from publish import Publisher
    store = Store.from_env()
    pub = Publisher(store).start() if store else None
    Handler.publisher = pub
    if not pub:
        logging.info("publish: off (no MSCLO_S3_* settings): viewers read everything from this server, and the loop is kept in memory only")
    if Handler.clouds is not None:
        from maps import Maps
        Handler.maps = Maps(Handler.clouds, publisher=pub).start()
    from aloft import Aloft
    Handler.aloft = Aloft(publisher=pub).start()
    if args.storms and Storms:
        Handler.storms = Storms(publisher=pub).start()
    elif args.storms:
        logging.warning("storms: off, because Pillow isn't installed (pip install -r requirements.txt)")
    if args.cloud3d and Cloud3D:
        Handler.cloud3d = Cloud3D(Handler.clouds, Handler.storms, sat=Handler.sat, publisher=pub).start()
    if pub:
        # Viewers read the national pictures from the bucket, so they never ask this server: keep building them anyway
        threading.Thread(target=_keep_publishing, args=(Handler.cloud3d, Handler.storms), daemon=True).start()
    elif args.cloud3d:
        logging.warning("cloud3d: off, because h5py isn't installed (pip install -r requirements.txt)")
    Handler.status_path = args.status or os.path.join(os.path.dirname(os.path.abspath(args.feed)), "status.json")
    Handler.watch = status.ProductWatch(status.msclo_products(Handler)).start()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    logging.info("traffic feed on http://%s:%d (feed: %s, %d aircraft)", args.host, args.port, args.feed,
                 Handler.feed.n)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
