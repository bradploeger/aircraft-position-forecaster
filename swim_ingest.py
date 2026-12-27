#!/usr/bin/env python3
"""
FAA SWIM (SWIFT portal / SCDS) ingest for the ADS-B forecaster.

What it does
- Connects to SCDS over Solace JMS (solace-pubsubplus) and consumes your
  SFDPS (en-route flight data) and TFMS (traffic flow) subscription queues.
- Parses flight plans, routes, assigned altitudes, track positions,
  departures, arrivals and cancellations into a thread-safe FlightPlanStore.
- Expands route strings ("KPHX..TFD.J50.SSO..ELP") into lat/lon waypoints using
  the FAA NASR 28-day subscription CSV files (fixes, navaids, airports, airways).
- Provides route-following predictions for aircraft that are conforming to
  their route, so forecasts turn at waypoints instead of flying straight.
- Drops flights of aircraft on the FAA's LADD list as they arrive, before anything about them is kept
  (ladd.py). Everything goes through FlightPlanStore.upsert, which asks the LADD gate first.

Credentials: fill in CONFIG below, or set environment variables, or put the
same keys in swim_config.json next to this file. Values come from your SCDS
subscription page on the SWIFT portal (host URL, message VPN, username,
password, and one queue name per subscribed product).

The XML parsers are written defensively from the published SFDPS (FIXM-based)
and TFMData R14 schemas but have not been run against live feeds. Run
    python3 swim_ingest.py --capture
once you have credentials: it saves sample messages to ./swim_samples/ and
prints what the parsers extracted, so any field-name differences are easy to fix.

SCDS terms to respect: data is not for NAS-impacting use, must not be
characterized as FAA data when redistributed, and LADD aircraft must be
blocked from display/distribution (list updated within five business days of
each monthly release).

Requires: Python 3.9+, numpy, solace-pubsubplus (pip install solace-pubsubplus)
"""
from __future__ import annotations
import os, re, sys, csv, json, math, time, glob, logging, threading, argparse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
import numpy as np

from ladd import LaddGate

# ============================================================================ credentials
CONFIG = {
    # --- paste these from your SCDS subscription details -------------------
    "host": "",            # e.g. "tcps://ems2.swim.faa.gov:55443"
    "vpn": "",             # message VPN name
    "username": "",
    "password": "",
    "queues": {            # queue name for each subscribed product ("" = not subscribed).
        "sfdps": "",       # If a subscription has its own credentials, use a dict instead:
        "tfms": "",        #   {"queue": "...", "username": "...", "password": "...", "host": "...", "vpn": "..."}
    },
    # --- local options -------------------------------------------------------
    "compression_level": 9,          # SCDS requires compressed connections
    "trust_store": "",               # folder of trusted CA certs (PEM); "" = build one automatically
    "nasr_dir": "nasr",              # folder with extracted NASR CSV files (FIX_BASE.csv, ...)
    "ladd_file": "industry_ladd.txt",  # monthly IndustryLADD list (any text/CSV format), see ladd.py
    "plans_file": "swim_plans.json",   # flight plan cache, reloaded at startup
    "sample_dir": "swim_samples",
    "samples_per_product": 0,        # >0 saves that many raw messages per product
}
ENV_MAP = {"host": "SWIM_HOST", "vpn": "SWIM_VPN", "username": "SWIM_USER", "password": "SWIM_PASSWORD"}


def load_config(path="swim_config.json"):
    cfg = json.loads(json.dumps(CONFIG))
    if os.path.exists(path):
        with open(path) as f:
            user = json.load(f)
        for k, v in user.items():
            if k == "queues":
                cfg["queues"].update(v)
            else:
                cfg[k] = v
    for k, env in ENV_MAP.items():
        if os.environ.get(env):
            cfg[k] = os.environ[env]
    for prod in list(cfg["queues"]):
        env = f"SWIM_QUEUE_{prod.upper()}"
        if os.environ.get(env):
            cfg["queues"][prod] = os.environ[env]
    return cfg


EARTH_NM = 3440.065
PLAN_MAX_AGE_S = 24 * 3600         # forget plans not updated for a day
PLANS_VERSION = 2                  # format of swim_plans.json
WAYPOINTS_IDLE_S = 600             # drop a plan's expanded route when unused this long (rebuilt if needed again)
PLANS_SAVE_EVERY_S = 600          # flight plans saved for restarts (SWIM resends what a restart misses)
POS_MAX_AGE_S = 90                 # SWIM positions older than this are not used for gap filling
AIRPORTS_POS_AGE_S = 900            # an FAA track this recent says which flight the aircraft is on
XTD_MAX_NM = 8.0                   # max cross-track distance to count as "on route"
TRACK_DIFF_MAX = 45.0              # max angle between aircraft track and route leg
COURSE_NM = 1.0                    # a point nearer than this says little about which way an aircraft is going
DIRECT_DIFF_MAX = 12.0             # heading straight at a later route point -> "cleared direct"


# ============================================================================ geometry
def gc_dist(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_NM * math.asin(min(1.0, math.sqrt(a)))


def gc_brg(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(y, x)) % 360


def gc_dest(lat, lon, brg, d_nm):
    p1, l1, b, d = math.radians(lat), math.radians(lon), math.radians(brg), d_nm / EARTH_NM
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b))
    l2 = l1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return math.degrees(p2), (math.degrees(l2) + 540) % 360 - 180


def angdiff(a, b):
    return abs((a - b + 180) % 360 - 180)


def cross_along(lat, lon, lat1, lon1, lat2, lon2):
    """Cross-track and along-track distance (NM) of a point relative to leg 1->2."""
    d13 = gc_dist(lat1, lon1, lat, lon) / EARTH_NM
    t13, t12 = math.radians(gc_brg(lat1, lon1, lat, lon)), math.radians(gc_brg(lat1, lon1, lat2, lon2))
    xt = math.asin(max(-1, min(1, math.sin(d13) * math.sin(t13 - t12))))
    at = math.acos(max(-1, min(1, math.cos(d13) / max(math.cos(xt), 1e-12))))
    if math.cos(t13 - t12) < 0:
        at = -at
    return xt * EARTH_NM, at * EARTH_NM


def gc_interp(lat1, lon1, lat2, lon2, f):
    """Point a fraction f of the way along the great circle 1->2."""
    p1, l1, p2, l2 = map(math.radians, (lat1, lon1, lat2, lon2))
    d = 2 * math.asin(math.sqrt(math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin((l2 - l1) / 2) ** 2))
    if d < 1e-9:
        return lat1, lon1
    a, b = math.sin((1 - f) * d) / math.sin(d), math.sin(f * d) / math.sin(d)
    x = a * math.cos(p1) * math.cos(l1) + b * math.cos(p2) * math.cos(l2)
    y = a * math.cos(p1) * math.sin(l1) + b * math.cos(p2) * math.sin(l2)
    z = a * math.sin(p1) + b * math.sin(p2)
    return math.degrees(math.atan2(z, math.hypot(x, y))), math.degrees(math.atan2(y, x))


# ============================================================================ NASR navigation data
class NavData:
    """Fixes, navaids, airports and airways from FAA NASR CSV files.

    Download the current 28-day subscription from the FAA (nfdc.faa.gov, "28 Day NASR
    Subscription"), extract the CSV data, and point CONFIG["nasr_dir"] at that folder.
    Any CSV with an identifier column and decimal lat/lon columns is accepted, so a
    simple 'ident,lat,lon' file of your own also works.
    """
    ID_COLS = ("FIX_ID", "NAV_ID", "ARPT_ID", "ICAO_ID", "IDENT", "ID", "ident")
    LAT_COLS = ("LAT_DECIMAL", "LAT", "LATITUDE", "lat", "latitude")
    LON_COLS = ("LONG_DECIMAL", "LON", "LONG", "LONGITUDE", "lon", "longitude")

    def __init__(self):
        self.points: dict[str, list[tuple[float, float]]] = {}
        self.airways: dict[str, list[str]] = {}
        self.stars: dict[str, Procedure] = {}      # arrivals and departures by name, such as FROGZ5
        self.dps: dict[str, Procedure] = {}

    def _load_procedures(self, rows, store, code):
        """STAR_RTE.csv or DP_RTE.csv: each procedure's transitions and bodies, as lists of fixes in the order flown."""
        groups = {}
        for r in rows:
            name = next((x for x in (r.get(code) or "").upper().split(".") if PROC_RE.match(x)), None)
            if name and r.get("POINT"):
                groups.setdefault((name, r["ROUTE_PORTION_TYPE"], r["ROUTE_NAME"], r["BODY_SEQ"], r.get("ARPT_RWY_ASSOC") or ""), []).append(
                    (int(r["POINT_SEQ"] or 0), r["POINT"].strip().upper()))
        for (name, kind, _, _, assoc), pts in groups.items():
            proc = store.setdefault(name, Procedure())
            seq = [p for _, p in sorted(pts)]
            if kind == "BODY":
                proc.bodies.append((seq, {x.strip().upper() for x in assoc.split(",")}))
            else:
                proc.transitions.append(seq)

    def procedure(self, store, name):
        """By name, or by its newest or older number when that one isn't in this month's data (FROGZ4 for FROGZ5)."""
        if name in store or not PROC_RE.match(name):
            return store.get(name)
        return next((store[name[:-1] + d] for d in "123456789" if name[:-1] + d in store), None)

    def add(self, ident, lat, lon):
        ident = ident.strip().upper()
        if not ident:
            return
        lst = self.points.setdefault(ident, [])
        if all(abs(lat - a) > 1e-4 or abs(lon - b) > 1e-4 for a, b in lst):
            lst.append((lat, lon))

    def load_dir(self, path):
        if not path or not os.path.isdir(path):
            logging.warning("NASR folder %r not found: route following disabled until it is provided", path)
            return self
        for fn in glob.glob(os.path.join(path, "**", "*.csv"), recursive=True):
            base = os.path.basename(fn).upper()
            try:
                with open(fn, newline="", encoding="utf-8", errors="replace") as f:
                    rd = csv.DictReader(f)
                    cols = rd.fieldnames or []
                    if base.startswith("AWY_BASE") or ("AWY_ID" in cols and "AIRWAY_STRING" in cols):
                        for r in rd:
                            seq = [x.upper() for x in (r.get("AIRWAY_STRING") or "").split()]
                            aid = (r.get("AWY_ID") or "").strip().upper()
                            if aid and seq and aid not in self.airways:
                                self.airways[aid] = seq
                        continue
                    if base in ("STAR_RTE.CSV", "DP_RTE.CSV"):
                        star = base.startswith("STAR")
                        self._load_procedures(rd, self.stars if star else self.dps, "STAR_COMPUTER_CODE" if star else "DP_COMPUTER_CODE")
                        continue
                    ids = [c for c in self.ID_COLS if c in cols]
                    la = next((c for c in self.LAT_COLS if c in cols), None)
                    lo = next((c for c in self.LON_COLS if c in cols), None)
                    if not ids or not la or not lo:
                        continue
                    for r in rd:
                        try:
                            lat, lon = float(r[la]), float(r[lo])
                        except (TypeError, ValueError):
                            continue
                        for c in ids:
                            if r.get(c):
                                self.add(r[c], lat, lon)
            except OSError as e:
                logging.warning("could not read %s: %s", fn, e)
        logging.info("NASR: %d identifiers, %d airways", len(self.points), len(self.airways))
        return self

    def lookup(self, ident, near=None):
        cands = self.points.get(ident.upper())
        if not cands:
            # 3-letter US airport ids are often filed with/without the K prefix
            if len(ident) == 4 and ident[0] == "K":
                cands = self.points.get(ident[1:])
            elif len(ident) == 3:
                cands = self.points.get("K" + ident)
        if not cands:
            return None
        if near is None or len(cands) == 1:
            return cands[0]
        return min(cands, key=lambda p: gc_dist(near[0], near[1], p[0], p[1]))


class Procedure:
    """An arrival or a departure: transitions (en-route part) and bodies (the part near the airport, often one per runway)."""

    def __init__(self):
        self.transitions, self.bodies = [], []             # [fixes], [(fixes, {"MIA/09", "TMB"})]

    def body(self, airport, runway=None, last=False):
        """The fixes near the airport: for the runway if it's known, else those that every runway there has in common
        (from the start of an arrival, or, with last, up to the end of a departure)."""
        apt = airport[1:] if len(airport or "") == 4 and airport[0] == "K" else airport or ""
        fits = [seq for seq, where in self.bodies if any(w.split("/")[0] == apt for w in where)]
        if runway:
            fits = [seq for seq, where in self.bodies if f"{apt}/{runway}" in where] or fits
        if not fits:
            return []
        if last:
            fits = [f[::-1] for f in fits]
        n = 0
        while all(len(f) > n and f[n] == fits[0][n] for f in fits):
            n += 1
        return fits[0][:n][::-1] if last else fits[0][:n]

    def arrival(self, fix, airport, runway=None):
        """The fixes after `fix` on the way in."""
        body = self.body(airport, runway)
        for tr in self.transitions:
            if fix in tr:
                rest = tr[tr.index(fix) + 1:]
                return rest + (body[1:] if body and (rest or tr)[-1] == body[0] else [])
        return body[body.index(fix) + 1:] if fix in body else body

    def departure(self, fix, airport, runway=None):
        """The fixes before `fix` on the way out."""
        body = self.body(airport, runway, last=True)
        for tr in self.transitions:
            if fix in tr and (not body or tr[0] == body[-1]):
                return (body[:-1] if body else []) + tr[:tr.index(fix)]
        return body[:body.index(fix)] if fix in body else body


PROC_RE = re.compile(r"^[A-Z]{3,6}[1-9]$")                                 # FROGZ5
LATLON_RE = re.compile(r"^(\d{2})(\d{2})?([NS])(\d{3})(\d{2})?([EW])$")   # 3407N11145W / 34N111W
FRD_RE = re.compile(r"^([A-Z]{2,5})(\d{3})(\d{3})$")                       # fix-radial-distance
AIRPORT_RE = re.compile(r"^[A-Z0-9]{3,4}$")
AIRWAY_RE = re.compile(r"^[A-Z]{1,2}\d{1,4}[A-Z]?$")


def expand_route(route: str, nav: NavData, dep=None, arr=None, dep_rwy=None, arr_rwy=None):
    """Turn a NAS route string into [(lat, lon, ident), ...]. Arrivals and departures are filled in from the FAA's
    tables; where they depend on a runway that isn't given, only the part common to every runway is. Unknown tokens
    (speed/altitude suffixes) are skipped."""
    if not route:
        return []
    txt = route.upper().replace("+", "").replace("/.", ".")
    toks = [t.split("/")[0] for t in re.split(r"[.\s]+", txt) if t and t != "DCT"]
    pts = []
    last = None
    if dep:
        p = nav.lookup(dep)
        if p:
            pts.append((p[0], p[1], dep)); last = p
    i = 0
    while i < len(toks):
        tok = toks[i]
        # arrival or departure procedure
        star, dp = nav.procedure(nav.stars, tok), nav.procedure(nav.dps, tok)
        names = None
        if star is not None and arr and pts and (dp is None or i > 0 and len(pts) > 1):
            names = star.arrival(pts[-1][2], arr, arr_rwy)
        elif dp is not None and dep and i + 1 < len(toks):
            names = dp.departure(toks[i + 1], dep, dep_rwy)
        if names is not None:
            for fx in names:
                p = nav.lookup(fx, last)
                if p and gc_dist(last[0], last[1], p[0], p[1]) < 500 if last else p:
                    if not pts or gc_dist(pts[-1][0], pts[-1][1], p[0], p[1]) > 0.5:
                        pts.append((p[0], p[1], fx)); last = p
            i += 1
            continue
        # airway between two fixes
        if tok in nav.airways and pts and i + 1 < len(toks):
            seq = nav.airways[tok]
            a, b = pts[-1][2], toks[i + 1].split("/")[0]
            if a in seq and b in seq:
                ia, ib = seq.index(a), seq.index(b)
                step = 1 if ib > ia else -1
                for fx in seq[ia + step: ib: step]:
                    p = nav.lookup(fx, last)
                    if p:
                        pts.append((p[0], p[1], fx)); last = p
            i += 1
            continue
        p = None
        m = LATLON_RE.match(tok)
        if m:
            lat = int(m[1]) + (int(m[2]) if m[2] else 0) / 60
            lon = int(m[4]) + (int(m[5]) if m[5] else 0) / 60
            p = (lat * (1 if m[3] == "N" else -1), lon * (1 if m[6] == "E" else -1))
        elif FRD_RE.match(tok) and not nav.lookup(tok):
            m = FRD_RE.match(tok)
            base = nav.lookup(m[1], last)
            if base:   # radial is magnetic; CONUS variation is ignored (a few NM error at most)
                p = gc_dest(base[0], base[1], float(m[2]), float(m[3]))
        elif not AIRWAY_RE.match(tok) or nav.lookup(tok):
            p = nav.lookup(tok, last)
        if p and (not pts or gc_dist(pts[-1][0], pts[-1][1], p[0], p[1]) > 0.5):
            # reject obviously wrong lookups (identifier reused far away)
            if last is None or gc_dist(last[0], last[1], p[0], p[1]) < 1500:
                pts.append((p[0], p[1], tok)); last = p
        i += 1
    if arr:
        p = nav.lookup(arr, last)
        if p and (not pts or pts[-1][2] != arr):
            pts.append((p[0], p[1], arr))
    return pts


# ============================================================================ flight plans
@dataclass
class FlightPlan:
    callsign: str
    hex: str = ""
    route: str = ""
    dep: str = ""
    arr: str = ""
    actype: str = ""
    assigned_alt: float | None = None     # ft
    updated: float = 0.0
    closed: bool = False
    departed: float | None = None
    # latest radar-derived position (for gap filling)
    pos_t: float | None = None
    pos_lat: float | None = None
    pos_lon: float | None = None
    pos_alt: float | None = None
    pos_gs: float | None = None
    pos_trk: float | None = None
    gufi: str = ""                        # SFDPS flight id of the flight currently being tracked
    _pts: list | None = field(default=None, repr=False)
    _pts_key: str = field(default="", repr=False)
    _geo: object = field(default=None, repr=False)
    _pts_used: float = field(default=0.0, repr=False)

    def waypoints(self, nav: NavData):
        self._pts_used = time.time()
        key = f"{self.route}|{self.dep}|{self.arr}"
        if self._pts is None or self._pts_key != key:
            self._pts = expand_route(self.route, nav, self.dep or None, self.arr or None)
            self._pts_key = key
            self._geo = None
        return self._pts

    def geometry(self, nav: NavData):
        """The route's waypoints as arrays, with each leg's length and starting course: computed once per route."""
        pts = self.waypoints(nav)
        if self._geo is None:
            self._geo = route_geometry(pts)
        return self._geo

    def drop_waypoints(self):
        self._pts, self._pts_key, self._geo = None, "", None


SAVED_FIELDS = tuple(k for k in FlightPlan.__dataclass_fields__ if not k.startswith("_"))


class FlightPlanStore:
    def __init__(self, nav: NavData, gate: LaddGate | None = None):
        self.nav = nav
        self.gate = gate                       # drops LADD aircraft (None only in tests)
        self.refused = threading.local()       # .any: this thread has had a flight dropped (see SwimClient._on_payload)
        self.lock = threading.Lock()
        self.by_call: dict[str, FlightPlan] = {}
        self.hex_index: dict[str, str] = {}
        self.ident: dict[str, list] = {}       # gufi -> [hex, type, updated, departure, arrival, callsign]
        self.counts = {"sfdps": 0, "tfms": 0, "parsed": 0, "errors": 0}

    def upsert(self, callsign, **kw):
        callsign = callsign.strip().upper()
        reg = kw.pop("reg", None)
        if not callsign:
            return
        with self.lock:
            if self.gate is not None and self.gate.refuse(callsign, kw.get("hex") or "", kw.get("gufi") or "", reg,
                                                          active=kw.get("pos_t") is not None):
                self.refused.any = True
                self._forget(callsign, kw.get("hex"))      # including what came before we knew
                return
            fp = self.by_call.get(callsign)
            if fp is None:
                fp = self.by_call[callsign] = FlightPlan(callsign)
            gufi = kw.pop("gufi", None)
            if gufi:
                # Callsigns are reused, so the airframe is remembered per flight (gufi). Plans for a later
                # flight can arrive while this one is airborne: only a position switches flights.
                idn = self.ident.setdefault(gufi, ["", "", 0.0, "", "", callsign])
                idn[0] = kw.get("hex") or idn[0]; idn[1] = kw.get("actype") or idn[1]; idn[2] = time.time()
                idn[3] = sys.intern(kw.get("dep") or idn[3]); idn[4] = sys.intern(kw.get("arr") or idn[4])
                if kw.get("pos_t") is not None and (fp.pos_t is None or kw["pos_t"] >= fp.pos_t):
                    if fp.gufi != gufi:
                        fp.hex, fp.assigned_alt = "", None
                        if fp.gufi:                    # a different flight: don't keep the old one's type
                            fp.actype = ""
                        fp.gufi = gufi
                    kw["hex"], kw["actype"], kw["closed"] = idn[0], idn[1], False
                elif fp.gufi and fp.gufi != gufi:
                    for k in ("hex", "actype", "assigned_alt", "closed", "departed"):
                        kw.pop(k, None)
            old_hex = fp.hex
            for k, v in kw.items():
                if v is None or v == "":
                    continue
                if k.startswith("pos_") and fp.pos_t is not None and kw.get("pos_t") is not None \
                        and kw["pos_t"] < fp.pos_t:
                    continue           # older position than we have
                setattr(fp, k, v)
            fp.updated = time.time()
            if old_hex and old_hex != fp.hex and self.hex_index.get(old_hex) == callsign:
                del self.hex_index[old_hex]
            if fp.hex:
                self.hex_index[fp.hex] = callsign

    def _forget(self, callsign, hx=None):
        """Remove everything about a call sign, and about whichever flight has the ICAO address."""
        for cs in {callsign, self.hex_index.get(hx) if hx else None}:
            fp = self.by_call.pop(cs, None) if cs else None
            if fp is None:
                continue
            if fp.hex and self.hex_index.get(fp.hex) == cs:
                del self.hex_index[fp.hex]
            for g in [g for g, v in self.ident.items() if v[5] == cs]:
                del self.ident[g]

    def forget(self, callsign, hx=None):
        with self.lock:
            self._forget(callsign, hx)

    def purge(self):
        """After the lists change: remove aircraft that are now listed, or everything if FAA data may not be used."""
        with self.lock:
            if not self.gate.open:
                self.by_call.clear(); self.hex_index.clear(); self.ident.clear()
                return
            for cs, hx in [(cs, fp.hex) for cs, fp in self.by_call.items() if self.gate.faa_listed(fp.hex, cs)]:
                self._forget(cs, hx)
            for g in [g for g, v in self.ident.items() if self.gate.faa_listed(v[0], v[5])]:
                del self.ident[g]

    def listed_count(self):
        """Listed aircraft in here: 0 unless something is wrong. For the hourly check in ladd_log.jsonl."""
        with self.lock:
            return sum(1 for cs, fp in self.by_call.items() if self.gate.faa_listed(fp.hex, cs))

    def get(self, callsign=None, hx=None):
        with self.lock:
            if hx and callsign:                    # two flights can be filed under one address: this one's own first
                fp = self.by_call.get(callsign.strip().upper())
                if fp and not fp.closed and fp.hex == hx:
                    return fp
            if hx and hx in self.hex_index:
                fp = self.by_call.get(self.hex_index[hx])
                if fp and not fp.closed:
                    return fp
            if callsign:
                fp = self.by_call.get(callsign.strip().upper())
                if fp and not fp.closed:
                    return fp
        return None

    def airports(self, fp, now, on_route):
        """(departure, arrival) codes of the flight fp is on now, "" where unknown.

        A plan for the callsign's next flight replaces fp.dep and fp.arr while this one is still airborne, so
        they come from the flight (gufi) the FAA is tracking. Without a recent track, they are trusted only
        when the aircraft is on the plan's route (on_route)."""
        with self.lock:
            idn = self.ident.get(fp.gufi) if fp.gufi and fp.pos_t is not None and now - fp.pos_t <= AIRPORTS_POS_AGE_S else None
            dep, arr = (idn[3], idn[4]) if idn else (fp.dep, fp.arr) if on_route else ("", "")
        # Flights filed in the air can start or end at a fix or a radial and distance instead of an airport.
        return tuple(x if AIRPORT_RE.match(x) else "" for x in (dep, arr))

    def recent_positions(self, now, max_age=POS_MAX_AGE_S):
        with self.lock:
            return [fp for fp in self.by_call.values()
                    if not fp.closed and fp.pos_t is not None and now - fp.pos_t <= max_age]

    def prune(self, now):
        with self.lock:
            for k in [k for k, fp in self.by_call.items() if now - fp.updated > PLAN_MAX_AGE_S
                      or (fp.closed and now - fp.updated > 1800)]:
                fp = self.by_call.pop(k)
                if fp.hex and self.hex_index.get(fp.hex) == k:
                    del self.hex_index[fp.hex]
            for g in [g for g, v in self.ident.items() if now - v[2] > PLAN_MAX_AGE_S]:
                del self.ident[g]

    def drop_idle_waypoints(self, now):
        """Free the expanded routes of flights that are no longer being followed."""
        with self.lock:
            for fp in self.by_call.values():
                if fp._pts is not None and now - fp._pts_used > WAYPOINTS_IDLE_S:
                    fp.drop_waypoints()

    def save(self, path):
        """Written a few hundred plans at a time, so saving needs little extra memory and never holds the lock for long."""
        dumps = lambda x: json.dumps(x, separators=(",", ":"))
        tmp = path + ".tmp"
        with self.lock:
            ident = dumps(self.ident)
            plans = [fp for fp in self.by_call.values() if not fp.closed]
        with open(tmp, "w") as f:
            f.write(f'{{"saved":{time.time()},"version":{PLANS_VERSION},"ident":{ident},"plans":[')
            for a in range(0, len(plans), 500):
                with self.lock:
                    part = dumps([{k: getattr(fp, k) for k in SAVED_FIELDS} for fp in plans[a:a + 500]])
                f.write(("," if a else "") + part[1:-1])
            f.write("]}")
        os.replace(tmp, path)

    def load(self, path):
        try:
            with open(path) as f:
                doc = json.load(f)
        except (OSError, json.JSONDecodeError):
            return 0
        n = 0
        current = doc.get("version", 1) >= PLANS_VERSION
        if current:
            # older files have no airports here
            self.ident = {g: (v + ["", "", ""])[:6] for g, v in (doc.get("ident") or {}).items()}
        for d in doc.get("plans", []):
            if not current:                # older files hold altitudes that were scaled wrongly
                d["assigned_alt"] = d["pos_alt"] = d["pos_t"] = None
            if time.time() - d.get("updated", 0) > PLAN_MAX_AGE_S:
                continue
            fp = FlightPlan(**{k: v for k, v in d.items() if k in FlightPlan.__dataclass_fields__})
            self.by_call[fp.callsign] = fp
            if fp.hex:
                self.hex_index[fp.hex] = fp.callsign
            n += 1
        # Flights saved before the call sign was: whose they are can't be checked, so only those of a plan are kept.
        mine = {fp.gufi: fp.callsign for fp in self.by_call.values() if fp.gufi}
        for g, v in list(self.ident.items()):
            v[5] = v[5] or mine.get(g, "")
            if not v[5]:
                del self.ident[g]
        if self.gate is not None:
            self.purge()
        logging.info("loaded %d cached flight plans", n)
        return n


# ============================================================================ XML parsing
class _LocalNames(dict):
    """Tag or attribute name -> the name without its namespace, worked out once per distinct name."""
    def __missing__(self, tag):
        name = tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""
        if len(self) < 10000:
            self[tag] = name
        return name


_LOCAL = _LocalNames()
local = _LOCAL.__getitem__


def find_all(el, name):
    names = _LOCAL
    return [e for e in el.iter() if names[e.tag] == name]


def find1(el, *names):
    loc = _LOCAL
    for n in names:
        for e in el.iter():
            if loc[e.tag] == n:
                return e
    return None


def attr(el, *names):
    if el is None:
        return None
    for n in names:
        for k, v in el.attrib.items():
            if local(k) == n and v != "":
                return v
    return None


def text(el):
    return el.text.strip() if el is not None and el.text and el.text.strip() else None


def to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_time(s):
    """ISO-8601 -> epoch seconds (UTC)."""
    if not s:
        return None
    s = s.strip().replace("Z", "+00:00")
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            from datetime import timezone
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def norm_hex(v):
    if not v:
        return ""
    v = v.strip().lower()
    if re.fullmatch(r"[0-9a-f]{6}", v):
        return v
    if re.fullmatch(r"[0-7]{8}", v):           # octal Mode S code
        return f"{int(v, 8):06x}"
    return ""


def alt_hundreds(v):
    """TFMS altitude in hundreds of feet: '350', '350C', 'FL350', '009' -> feet."""
    m = re.search(r"\d+(?:\.\d+)?", str(v)) if v is not None else None
    if not m:
        return None
    x = float(m[0])
    return x * 100 if x < 1000 else x


def alt_uom(el):
    """SFDPS altitude element -> feet, using its unit: FEET (900.0 is 900 ft) or FLIGHT_LEVEL."""
    x = to_float(text(el))
    if x is None:
        return None
    unit = (attr(el, "uom") or "FEET").upper()
    return x * 100 if unit in ("FLIGHT_LEVEL", "FL") else x / 0.3048 if unit.startswith("MET") else x


def adsb_address(name_values):
    """ICAO address of the tracked aircraft from a track message's supplemental data ('-A874A4')."""
    for e in name_values:
        if attr(e, "name") == "ADSB_02M_52B":
            m = re.search(r"-([0-9A-Fa-f]{6})$", attr(e, "value") or "")
            return m[1].lower() if m and m[1] not in ("000000", "FFFFFF") else ""
    return ""


def parse_sfdps(xml_text: str, store: FlightPlanStore):
    """SFDPS flight messages (FIXM-based 'MessageCollection' of 'flight' elements)."""
    root = ET.fromstring(xml_text)
    n = 0
    flights = find_all(root, "flight") or ([root] if local(root.tag) == "flight" else [])
    for fl in flights:
        # first element of each tag in the flight, in document order: one pass instead of one per field
        idx, every = {}, {"route": [], "nameValue": []}
        for e in fl.iter():
            name = _LOCAL[e.tag]
            if name not in idx:
                idx[name] = e
            if name in every:
                every[name].append(e)
        f1 = lambda *names: next((idx[n] for n in names if n in idx), None)
        fid = f1("flightIdentification")
        cs = attr(fid, "aircraftIdentification")
        if not cs:
            continue
        src = (attr(fl, "source") or "").upper()
        ts = parse_time(attr(fl, "timestamp"))
        kw = {}
        ad = f1("aircraftDescription")
        kw["gufi"] = text(f1("gufi"))
        kw["hex"] = adsb_address(every["nameValue"]) or norm_hex(attr(ad, "aircraftAddress", "modeSCode"))
        kw["reg"] = attr(ad, "registration")
        kw["actype"] = text(find1(ad, "icaoModelIdentifier")) if ad is not None else None
        kw["dep"] = attr(f1("departure"), "departurePoint")
        kw["arr"] = attr(f1("arrival"), "arrivalPoint")
        for rt in every["route"]:
            r = attr(rt, "nasRouteText", "rawRouteText", "routeText")
            if r:
                kw["route"] = r
                break
        aa = f1("assignedAltitude")
        if aa is not None:
            # 0 = no altitude to level at (VFR, or a block altitude)
            kw["assigned_alt"] = alt_uom(find1(aa, "simple", "vfrPlus")) or 0.0
        # radar track position (TH messages)
        ep = f1("enRoute")
        pos = find1(ep, "position") if ep is not None else None
        if pos is not None:
            p = text(find1(pos, "pos"))
            if p:
                try:
                    lat, lon = map(float, p.split()[:2])
                    kw.update(pos_t=parse_time(attr(pos, "positionTime")) or ts or time.time(),
                              pos_lat=lat, pos_lon=lon,
                              pos_alt=alt_uom(find1(pos, "altitude", "targetAltitude")),
                              pos_gs=to_float(text(find1(pos, "surveillance"))))
                    tv = find1(pos, "trackVelocity")
                    if tv is not None:
                        vx, vy = to_float(text(find1(tv, "x"))), to_float(text(find1(tv, "y")))
                        if vx is not None and vy is not None:
                            kw["pos_trk"] = math.degrees(math.atan2(vx, vy)) % 360
                            kw["pos_gs"] = kw.get("pos_gs") or math.hypot(vx, vy)
                except ValueError:
                    pass
        if src in ("DH",) or f1("actual") is not None and attr(f1("departure"), "departureTime"):
            kw["departed"] = ts
        if src in ("CL", "AH_CANCEL") or f1("cancellation") is not None or \
                (attr(fl, "flightStatus") or "").upper() in ("CANCELLED", "COMPLETED"):
            kw["closed"] = True
        store.upsert(cs, **kw)
        n += 1
    return n


def dms(el):
    """TFMS latitudeDMS/longitudeDMS element -> decimal degrees."""
    if el is None:
        return None
    d, m, s = (to_float(attr(el, k)) or 0 for k in ("degrees", "minutes", "seconds"))
    v = d + m / 60 + s / 3600
    return -v if (attr(el, "direction") or "").upper() in ("SOUTH", "WEST", "S", "W") else v


def parse_tfms(xml_text: str, store: FlightPlanStore):
    """TFMData R14 'fltdMessage' elements (flight plans, track info, departures, arrivals)."""
    root = ET.fromstring(xml_text)
    n = 0
    for m in find_all(root, "fltdMessage"):
        cs = attr(m, "acid")
        if not cs:
            continue
        mt = (attr(m, "msgType") or "").lower()
        ts = parse_time(attr(m, "sourceTimeStamp")) or time.time()
        kw = {"dep": attr(m, "depArpt"), "arr": attr(m, "arrArpt")}
        if "trackinformation" in mt:
            lat = dms(find1(m, "latitudeDMS")); lon = dms(find1(m, "longitudeDMS"))
            ra = find1(m, "reportedAltitude")
            if lat is not None and lon is not None:
                kw.update(pos_t=ts, pos_lat=lat, pos_lon=lon,
                          pos_gs=to_float(text(find1(m, "speed"))),
                          # The <assignedAltitude> inside <reportedAltitude> is the aircraft's current
                          # altitude, not its clearance, so it must not be used as the level-off altitude.
                          pos_alt=alt_hundreds(text(find1(ra, "simpleAltitude")) if ra is not None else None))
        if "flightplan" in mt or "amendment" in mt or "flightcreate" in mt:
            for e in m.iter():
                ln = local(e.tag).lower()
                if "route" in ln and text(e) and re.search(r"[A-Z]{2,}", text(e)):
                    kw["route"] = text(e)
                    break
            at = find1(m, "aircraftModel", "aircraftType")
            kw["actype"] = text(at)
            ra = find1(m, "requestedAltitude", "assignedAltitude")
            if ra is not None:
                kw["assigned_alt"] = alt_hundreds(text(find1(ra, "simpleAltitude")) or text(ra))
        if "departure" in mt:
            kw["departed"] = ts
        if "arrival" in mt or "cancel" in mt:
            kw["closed"] = True
        store.upsert(cs, **kw)
        n += 1
    return n


PARSERS = {"sfdps": parse_sfdps, "tfms": parse_tfms}


# ============================================================================ route prediction
@dataclass
class RoutePath:
    lats: np.ndarray
    lons: np.ndarray
    cum: np.ndarray            # cumulative distance (NM) from the aircraft position
    mode: str                  # "on_route" or "direct"
    geo: object = None         # the whole route (RouteGeometry) ...
    nxt: int = 0               # ... and the index in it of the next point ahead: this path is the aircraft, then route[nxt:]


# Vectorised great-circle helpers: the same formulas as gc_dist, gc_brg, cross_along and gc_interp above.
def gc_dist_v(lat1, lon1, lat2, lon2):
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dl = np.radians(np.subtract(lon2, lon1))
    a = np.sin((p2 - p1) / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return 2 * EARTH_NM * np.arcsin(np.minimum(1.0, np.sqrt(a)))


def gc_brg_v(lat1, lon1, lat2, lon2):
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dl = np.radians(np.subtract(lon2, lon1))
    y = np.sin(dl) * np.cos(p2)
    x = np.cos(p1) * np.sin(p2) - np.sin(p1) * np.cos(p2) * np.cos(dl)
    return np.degrees(np.arctan2(y, x)) % 360


def gc_interp_v(lat1, lon1, lat2, lon2, f):
    p1, l1, p2, l2 = np.radians(lat1), np.radians(lon1), np.radians(lat2), np.radians(lon2)
    d = 2 * np.arcsin(np.sqrt(np.sin((p2 - p1) / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin((l2 - l1) / 2) ** 2))
    same = d < 1e-9
    sd = np.where(same, 1.0, np.sin(d))
    a, b = np.sin((1 - f) * d) / sd, np.sin(f * d) / sd
    x = a * np.cos(p1) * np.cos(l1) + b * np.cos(p2) * np.cos(l2)
    y = a * np.cos(p1) * np.sin(l1) + b * np.cos(p2) * np.sin(l2)
    z = a * np.sin(p1) + b * np.sin(p2)
    la, lo = np.degrees(np.arctan2(z, np.hypot(x, y))), np.degrees(np.arctan2(y, x))
    return np.where(same, lat1, la), np.where(same, lon1, lo)


class RouteGeometry:
    """A route's waypoints as arrays, with each leg's length and starting course (radians)."""
    __slots__ = ("lat", "lon", "leg", "t12", "rid", "js")

    def __init__(self, pts):
        self.rid = self.js = None                          # its name and JSON in the MSCLO Traffic feed (layers.py)
        self.lat = np.array([p[0] for p in pts], float)
        self.lon = np.array([p[1] for p in pts], float)
        if len(pts) >= 2:
            self.leg = gc_dist_v(self.lat[:-1], self.lon[:-1], self.lat[1:], self.lon[1:])
            self.t12 = np.radians(gc_brg_v(self.lat[:-1], self.lon[:-1], self.lat[1:], self.lon[1:]))
        else:
            self.leg = self.t12 = np.zeros(0)


def route_geometry(pts):
    return RouteGeometry(pts)


def _leg_tests(a_lat, a_lon, leg, t12, lat, lon):
    """Aircraft against route legs, element by element (cross_along, vectorised): distance from the leg's
    start (radians), along-track and cross-track distance (NM), and whether the leg passes the distance tests."""
    d13 = gc_dist_v(a_lat, a_lon, lat, lon) / EARTH_NM
    dt = np.radians(gc_brg_v(a_lat, a_lon, lat, lon)) - t12
    xt = np.arcsin(np.clip(np.sin(d13) * np.sin(dt), -1, 1))
    at = np.arccos(np.clip(np.cos(d13) / np.maximum(np.cos(xt), 1e-12), -1, 1))
    at = np.where(np.cos(dt) < 0, -at, at) * EARTH_NM
    xt = xt * EARTH_NM
    ok = (leg >= 0.5) & (at >= -5) & (at <= leg + 2) & (np.abs(xt) < XTD_MAX_NM)
    return d13, at, xt, ok


def build_path(lat, lon, trk, wpts, geo: RouteGeometry | None = None):
    """Decide whether an aircraft is following its route; return the path ahead or None.
    All legs are tested at once; only legs that pass the distance tests get the (rare) course check."""
    return build_paths([(lat, lon, trk, wpts, geo)])[0]


def build_paths(items):
    """build_path for many (lat, lon, trk, wpts, geo) at once: every leg of every route in one numpy pass."""
    out = [None] * len(items)
    todo = [(k, it, it[4] if it[4] is not None else RouteGeometry(it[3])) for k, it in enumerate(items) if len(it[3]) >= 2]
    if not todo:
        return out
    sizes = [len(g.leg) for _, _, g in todo]
    tests = _leg_tests(np.concatenate([g.lat[:-1] for _, _, g in todo]), np.concatenate([g.lon[:-1] for _, _, g in todo]),
                       np.concatenate([g.leg for _, _, g in todo]), np.concatenate([g.t12 for _, _, g in todo]),
                       np.repeat([float(it[0]) for _, it, _ in todo], sizes), np.repeat([float(it[1]) for _, it, _ in todo], sizes))
    a = 0
    for (k, (lat, lon, trk, wpts, _), g), n in zip(todo, sizes):
        out[k] = _choose_path(lat, lon, trk, wpts, g, *(x[a:a + n] for x in tests))
        a += n
    return out


def _choose_path(lat, lon, trk, wpts, g, d13, at, xt, ok):
    leg = g.leg
    best = None
    for i in np.nonzero(ok)[0]:                            # in leg order, as before
        i = int(i)
        f = min(max(at[i] / leg[i], 0), 1)
        a, b = wpts[i], wpts[i + 1]
        plat, plon = gc_interp(a[0], a[1], b[0], b[1], f)
        course = gc_brg(plat, plon, b[0], b[1]) if f < 0.999 else gc_brg(a[0], a[1], b[0], b[1])
        if angdiff(course, trk) < TRACK_DIFF_MAX and (best is None or abs(xt[i]) < best[0]):
            best = (abs(xt[i]), i + 1)
    mode = "on_route"
    if best is None:
        # cleared direct to a later fix?
        d = gc_dist_v(lat, lon, g.lat, g.lon)
        brg = gc_brg_v(lat, lon, g.lat, g.lon)
        m = (d > 5) & (np.abs((brg - trk + 180) % 360 - 180) < DIRECT_DIFF_MAX)
        if not m.any():
            return None
        best = (0, int(np.argmin(np.where(m, d, np.inf))))
        mode = "direct"
    nxt = best[1]
    lats = np.concatenate(([lat], g.lat[nxt:])); lons = np.concatenate(([lon], g.lon[nxt:]))
    # distance to the next waypoint, then the route's own (cached) leg lengths
    d0 = d13[nxt] * EARTH_NM if nxt < len(d13) else float(gc_dist_v(lat, lon, g.lat[nxt], g.lon[nxt]))
    cum = np.concatenate(([0.0], np.cumsum(np.concatenate(([d0], g.leg[nxt:])))))
    return RoutePath(lats, lons, cum, mode, g, nxt)


def along_path(path: RoutePath, dist_nm):
    """Position after flying dist_nm along the path (holds at the last point)."""
    if dist_nm >= path.cum[-1]:
        return path.lats[-1], path.lons[-1]
    k = int(np.searchsorted(path.cum, dist_nm, side="right")) - 1
    seg = path.cum[k + 1] - path.cum[k]
    f = 0.0 if seg <= 0 else (dist_nm - path.cum[k]) / seg
    return gc_interp(path.lats[k], path.lons[k], path.lats[k + 1], path.lons[k + 1], f)


def first_course(paths):
    """The course each path sets off on: towards its first point at least COURSE_NM ahead (or its last)."""
    k = [min(int(np.searchsorted(p.cum, COURSE_NM)), len(p.cum) - 1) for p in paths]
    at = lambda i, f: np.array([getattr(p, f)[j] for p, j in zip(paths, i)], float)
    zero = [0] * len(paths)
    return gc_brg_v(at(zero, "lats"), at(zero, "lons"), at(k, "lats"), at(k, "lons"))


def along_many(paths, dist):
    """along_path for many (path, distance) pairs at once: paths[i] with dist[i] (or dist[i, :] for several
    distances per path). Returns lat, lon arrays shaped like dist."""
    dist = np.asarray(dist, float)
    n = len(paths)
    if n == 0:
        return np.zeros(dist.shape), np.zeros(dist.shape)
    sizes = np.fromiter((len(p.cum) for p in paths), int, n)
    start = np.concatenate(([0], np.cumsum(sizes)[:-1]))
    end = start + sizes - 1                                # index of each path's last point
    cum = np.concatenate([p.cum for p in paths])
    lats = np.concatenate([p.lats for p in paths]); lons = np.concatenate([p.lons for p in paths])
    total = cum[end]
    # one sorted array for every path: each path's distances shifted past the previous path's end
    base = np.concatenate(([0.0], np.cumsum(total + 1.0)[:-1]))
    G = cum + np.repeat(base, sizes)
    shape = dist.shape
    d = dist.reshape(n, -1)
    m = d.shape[1]
    st, en, tot, bs = (np.repeat(v, m) for v in (start, end, total, base))
    d = d.ravel()
    k = np.searchsorted(G, d + bs, side="right") - 1
    k = np.clip(k, st, np.maximum(en - 1, st))
    seg = cum[np.minimum(k + 1, en)] - cum[k]
    f = np.where(seg > 0, (d - cum[k]) / np.where(seg > 0, seg, 1.0), 0.0)
    la, lo = gc_interp_v(lats[k], lons[k], lats[np.minimum(k + 1, en)], lons[np.minimum(k + 1, en)], f)
    # past the end (or a negative distance, as along_path's index wraps to the end): the last point
    last = (d >= tot) | (d < 0)
    la = np.where(last, lats[en], la); lo = np.where(last, lons[en], lo)
    return la.reshape(shape), lo.reshape(shape)


# ============================================================================ TLS trust store
def build_trust_store(folder="solace_truststore"):
    """The Solace client does not use the operating system's certificate store; it needs a
    folder of CA certificates, one PEM file each. Build it from the OS store (Windows/macOS/
    Linux via Python's ssl module) plus certifi's bundle if installed. Returns the folder."""
    import ssl
    pems = []
    try:
        ctx = ssl.create_default_context()
        ctx.load_default_certs()
        pems += [ssl.DER_cert_to_PEM_cert(d) for d in ctx.get_ca_certs(binary_form=True)]
    except Exception as e:
        logging.debug("OS certificate store not readable: %s", e)
    try:
        import certifi
        with open(certifi.where()) as f:
            bundle = f.read()
        pems += ["-----BEGIN CERTIFICATE-----" + p.split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----\n"
                 for p in bundle.split("-----BEGIN CERTIFICATE-----")[1:]]
    except ImportError:
        pass
    if not pems:
        raise RuntimeError("no CA certificates found: pip install certifi, or set trust_store in swim_config.json")
    os.makedirs(folder, exist_ok=True)
    for old in glob.glob(os.path.join(folder, "ca_*.pem")):
        os.remove(old)
    seen = set()
    for i, p in enumerate(pems):
        if p in seen:
            continue
        seen.add(p)
        with open(os.path.join(folder, f"ca_{i:04d}.pem"), "w") as f:
            f.write(p)
    logging.info("TLS trust store: %d CA certificates in %s", len(seen), folder)
    return os.path.abspath(folder)


# ============================================================================ Solace consumer
class SwimClient:
    """Consumes SCDS queues on background threads and feeds the FlightPlanStore."""

    def __init__(self, cfg, store: FlightPlanStore):
        self.cfg, self.store = cfg, store
        self.service = None
        self.receivers = []
        self.saved = {}

    def specs(self):
        """(product, settings) for every subscribed queue; per-queue values override the defaults."""
        out = []
        for product, q in self.cfg["queues"].items():
            if not q or product not in PARSERS:
                continue
            q = {"queue": q} if isinstance(q, str) else dict(q)
            spec = {k: q.get(k) or self.cfg.get(k) for k in ("host", "vpn", "username", "password")}
            spec["queue"] = q.get("queue")
            if all(spec.values()):
                out.append((product, spec))
            else:
                missing = [k for k, v in spec.items() if not v]
                logging.warning("SWIM %s subscription is missing %s", product, ", ".join(missing))
        return out

    def configured(self):
        return bool(self.specs())

    def _on_payload(self, product, payload: str):
        self.store.counts[product] = self.store.counts.get(product, 0) + 1
        gate = self.store.gate
        if gate is not None and not gate.open:             # no LADD list to go by: not even looked at
            gate.count(unread=1)
            return
        self.store.refused.any = False
        try:
            n = PARSERS[product](payload, self.store)
        except ET.ParseError as e:
            self.store.counts["errors"] += 1
            logging.debug("%s parse error: %s", product, e)
            return
        self.store.counts["parsed"] += n
        if gate is not None:
            gate.count(checked=n)
        lim = self.cfg.get("samples_per_product", 0)
        if lim and self.saved.get(product, 0) < lim and not self.store.refused.any:    # never a listed aircraft's message
            os.makedirs(self.cfg["sample_dir"], exist_ok=True)
            k = self.saved.get(product, 0)
            with open(os.path.join(self.cfg["sample_dir"], f"{product}_{k:04d}.xml"), "w") as f:
                f.write(payload)
            self.saved[product] = k + 1

    def start(self):
        if not self.configured():
            logging.warning("SWIM credentials not set: running on ADS-B only (edit CONFIG in swim_ingest.py)")
            return False
        from solace.messaging.messaging_service import MessagingService
        from solace.messaging.config.retry_strategy import RetryStrategy
        from solace.messaging.resources.queue import Queue
        from solace.messaging.receiver.message_receiver import MessageHandler
        from solace.messaging.config.solace_properties import (transport_layer_properties as tl,
                                                                 service_properties as sp,
                                                                 authentication_properties as au,
                                                                 transport_layer_security_properties as tls)
        trust = None
        services = {}
        client = self

        for product, spec in self.specs():
            key = (spec["host"], spec["vpn"], spec["username"], spec["password"])
            if key not in services:
                props = {tl.HOST: spec["host"], sp.VPN_NAME: spec["vpn"],
                         au.SCHEME_BASIC_USER_NAME: spec["username"], au.SCHEME_BASIC_PASSWORD: spec["password"],
                         tl.COMPRESSION_LEVEL: int(self.cfg.get("compression_level", 9))}
                if spec["host"].lower().startswith("tcps"):
                    if trust is None:
                        trust = self.cfg.get("trust_store") or build_trust_store()
                    props[tls.TRUST_STORE_PATH] = trust
                svc = (MessagingService.builder().from_properties(props)
                       .with_connection_retry_strategy(RetryStrategy.parametrized_retry(20, 5000))
                       .with_reconnection_retry_strategy(RetryStrategy.forever_retry(5000)).build())
                svc.connect()
                logging.info("SWIM: connected to %s as %s", spec["host"], spec["username"])
                services[key] = svc
            service = services[key]
            qname = spec["queue"]

            class Handler(MessageHandler):
                def __init__(self, prod, rcv_ref):
                    self.prod, self.rcv_ref = prod, rcv_ref

                def on_message(self, message):
                    payload = message.get_payload_as_string()
                    if payload is None:
                        b = message.get_payload_as_bytes()
                        payload = b.decode("utf-8", errors="replace") if b else ""
                    client._on_payload(self.prod, payload)
                    try:
                        self.rcv_ref[0].ack(message)
                    except Exception:
                        pass

            ref = [None]
            rcv = (service.create_persistent_message_receiver_builder()
                   .build(Queue.durable_exclusive_queue(qname)))
            ref[0] = rcv
            rcv.start()
            rcv.receive_async(Handler(product, ref))
            self.receivers.append(rcv)
            logging.info("SWIM: consuming %s from queue %s", product, qname)
        self.services = list(services.values())
        return True

    def stop(self):
        for r in self.receivers:
            try:
                r.terminate()
            except Exception:
                pass
        for svc in getattr(self, "services", []):
            try:
                svc.disconnect()
            except Exception:
                pass


# ============================================================================ fusion API used by the forecaster
class SwimFusion:
    def __init__(self, cfg=None, gate=None):
        self.cfg = cfg or load_config()
        self.gate = gate or LaddGate(self.cfg["ladd_file"])
        self.nav = NavData().load_dir(self.cfg["nasr_dir"])
        self.store = FlightPlanStore(self.nav, self.gate)
        self.gate.stores.append(self.store)
        self.store.load(self.cfg["plans_file"])
        self.save()                            # the saved plans, less any aircraft listed since
        self.client = SwimClient(self.cfg, self.store)
        self._last_save = self._last_tidy = time.time()

    def start(self):
        return self.client.start()

    def stop(self):
        self.client.stop()
        self.save()

    def save(self):
        if not self.gate.open:                 # nothing is kept while FAA data is off
            return
        try:
            self.store.save(self.cfg["plans_file"])
        except OSError as e:
            logging.warning("could not save flight plans: %s", e)

    def housekeeping(self, now):
        if now - self._last_tidy > 60:
            self.store.drop_idle_waypoints(now)
            self._last_tidy = now
        if now - self._last_save > PLANS_SAVE_EVERY_S:
            self.store.prune(now)
            self.save()
            self._last_save = now

    def plan_for(self, hx, callsign):
        return self.store.get(callsign=callsign, hx=hx)

    def route_path(self, hx, callsign, lat, lon, trk, on_ground):
        if on_ground or not self.nav.points:
            return None
        fp = self.plan_for(hx, callsign)
        if fp is None:
            return None
        return build_path(lat, lon, trk, fp.waypoints(self.nav), fp.geometry(self.nav))

    def path_for_plan(self, fp, lat, lon, trk, on_ground):
        if fp is None or on_ground or not self.nav.points:
            return None
        return build_path(lat, lon, trk, fp.waypoints(self.nav), fp.geometry(self.nav))

    def paths_for_plans(self, items):
        """path_for_plan for many (fp, lat, lon, trk, on_ground) at once."""
        out = [None] * len(items)
        if self.nav.points:
            k = [i for i, (fp, _, _, _, gnd) in enumerate(items) if fp is not None and not gnd]
            paths = build_paths([(*items[i][1:4], items[i][0].waypoints(self.nav), items[i][0].geometry(self.nav)) for i in k])
            for i, p in zip(k, paths):
                out[i] = p
        return out

    def status(self):
        c = self.store.counts
        return (f"SWIM msgs sfdps={c.get('sfdps', 0)} tfms={c.get('tfms', 0)} parsed={c['parsed']} "
                f"errors={c['errors']} plans={len(self.store.by_call)}")


# ============================================================================ CLI
def main():
    ap = argparse.ArgumentParser(description="SWIM ingest test tool")
    ap.add_argument("--capture", type=int, nargs="?", const=50, default=None,
                    help="connect, save N raw messages per product to swim_samples/, print parsed plans")
    ap.add_argument("--replay", help="parse saved sample files (folder) and print what was extracted")
    ap.add_argument("--route", help="expand a route string, e.g. 'KPHX..TFD.J50.SSO..KELP'")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config()
    if args.route:
        nav = NavData().load_dir(cfg["nasr_dir"])
        for p in expand_route(args.route, nav):
            print(f"{p[2]:>8} {p[0]:9.4f} {p[1]:10.4f}")
        return
    nav = NavData().load_dir(cfg["nasr_dir"])
    store = FlightPlanStore(nav, LaddGate(cfg["ladd_file"], log_path="", stats_path=""))
    if args.replay:
        for fn in sorted(glob.glob(os.path.join(args.replay, "*.xml"))):
            prod = "tfms" if os.path.basename(fn).startswith("tfms") else "sfdps"
            with open(fn) as f:
                PARSERS[prod](f.read(), store)
    else:
        cfg["samples_per_product"] = args.capture or 0
        cl = SwimClient(cfg, store)
        if not store.gate.open:
            print("Not connecting:", store.gate.why)
            return
        if not cl.start():
            return
        try:
            time.sleep(60)
        finally:
            cl.stop()
    for fp in list(store.by_call.values())[:40]:
        print(f"{fp.callsign:8} hex={fp.hex or '-':6} {fp.dep or '?'}->{fp.arr or '?'} type={fp.actype or '-'} "
              f"alt={fp.assigned_alt} pos={fp.pos_lat},{fp.pos_lon} route={fp.route[:60]!r} "
              f"wpts={len(fp.waypoints(nav))}")
    print(f"{len(store.by_call)} flights, counts={store.counts}")


if __name__ == "__main__":
    main()
