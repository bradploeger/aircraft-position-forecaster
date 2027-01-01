#!/usr/bin/env python3
"""
ADS-B position forecaster for the lower 48 and about 200 miles into Canada and Mexico (adsb.lol v2 API + optional FAA SWIM).

- Polls that whole area (area.py) in one adsb.lol request (a box query on its re-api), timed to keep the sum of
  position ages as low as the daily quota allows. A position's age counts from its last ADS-B fix, or from
  its last radar fix plus the radar's equivalent age (RadarModel), since radar is worth less; between fixes it is a flight-plan or
  dead-reckoning projection. The next query goes out once the age summed over aircraft and over time since
  the last one (age-seconds) reaches a threshold, which works out to querying in proportion to the square
  root of traffic; the threshold is set from TrafficCurve so the day's quota lasts the day. adsb.lol doesn't document
  the box query, so if it stops being accepted the forecaster falls back to the circles below for an
  hour, then tries the box again. --no-box keeps to the circles, which cover the lower 48 only.
- Otherwise polls adsb.lol 250 NM circles. The polling interval tunes itself (RateController):
  it speeds up slowly while requests succeed, backs off on HTTP 429, remembers the
  interval that triggered the 429, and only re-probes faster after a hold period that
  doubles each time the same limit is hit, so 429s become rare once the limit is found.
- Never sends adsb.lol two requests less than 20 s apart, across retries, keys and restarts.
- Only polls when people are looking (except to use up the day's quota, below), and only circles they are looking at: feed_server.py records the circle of each
  traffic request in demand.json, and a circle with no request in 15 minutes is skipped
  however stale its traffic is. Among the rest, picks the circle whose refresh removes the
  most forecast uncertainty, weighted by how much it is being viewed.
- Spreads a daily query budget (adsb.lol's quota, 500 by default) across the UTC day, less one spare, with
  the last request at 23:59:55 UTC. If so many are left that they only just fit in 22 s apart, they go out
  even with nobody looking, so none go to waste.
- With ADSBITALIA=1 it also asks ADSBItalia, a second ADS-B source, about the circles being viewed (adsbitalia.py).
  That has its own request rate and touches none of the rules above; if it fails, adsb.lol carries on alone.
- Dead-reckons each aircraft with ground speed + track (wind included), decaying turn
  rate, acceleration, and vertical rate capped at the selected/assigned altitude.
- With SWIM (swim_ingest.py) it also:
    * follows the filed/cleared route for aircraft conforming to it (turns at fixes),
    * levels aircraft at their ATC-assigned altitude,
    * fills gaps with radar-derived positions for flights adsb.lol is not seeing,
    * A/B-tests route-following against dead reckoning on live data and automatically
      stops using route-following for any class of traffic where it is worse.
- Learns error-vs-age curves per flight phase from re-observations.
- Learns how far SWIM radar fixes are from ADS-B fixes of the same aircraft at the same moment, and so
  how old an ADS-B fix would have to be to be as wrong as a fresh radar fix (RadarModel). A radar fix is
  treated as an ADS-B fix that much older, both when choosing between them and when timing queries.
- Forecasts are kept for up to MAX_STALE_S (15 min).
- Aircraft on the FAA's LADD list never meet the FAA data: they are dropped from it as it arrives (ladd.py), and
  tracked apart from everything else, from ADS-B alone (AdsbOnly). They aren't published unless SHOW_LISTED_AIRCRAFT=1.
- What gets published (feed.npz, public_positions.json) follows one rule: an aircraft gets a
  forecast position and path only when it has FAA data (a SWIM flight-plan route it is
  following). Every other aircraft is reported where it was last actually seen, with the age of
  that report, for up to observed_max_s() (105% of the time between box queries, so an aircraft is shown until
  the next query should have refreshed it; OBSERVED_MAX_S when not polling the box), and then not at all. Dead reckoning is still used
  internally to choose queries and to learn error rates, but it is never published.

Files
  positions.json         internal: every tracked aircraft that isn't on the LADD list + raw fixes + scheduler state
                         (reloaded at startup to resume tracking; written every STATE_SAVE_EVERY_S)
  public_positions.json  LADD aircraft removed, no internal state (written every STATE_SAVE_EVERY_S;
                         live traffic is served from feed.npz by feed_server.py)
  layers.npz             the MSCLO Traffic feed: FAA and ADS-B fixes, kept apart, with the routes and the matches between
                         them (written every LAYERS_EVERY_S; see layers.py)
  aircraft_info.json     per-aircraft details keyed by ICAO hex (identity only once unseen for an hour)
  aircraft_db.sqlite     type / registration / LADD flag per airframe (downloaded, refreshed weekly)
  swim_plans.json        flight plan cache (written by swim_ingest.py)
  last_request.json      when the last adsb.lol request went out and today's counts, written before each request
  demand.json            read only: which circles are being viewed (written by feed_server.py)
  id_salt.json           today's secret salt for the public ids (see anon.py)
  ladd_log.jsonl, ladd_stats.json   what was dropped from the FAA data because of the LADD list (see ladd.py)
  status.json            aircraft counts and queries over the last 24 hours, error model figures (written every
                         minute; feed_server.py shows it at /status)

Requires: Python 3.9+, numpy; for SWIM also solace-pubsubplus.
Run:  python3 adsb_forecaster.py          (python3 adsb_forecaster.py --help for options)
adsb.lol: ODbL data, load-based rate limits; set ADSBLOL_API_KEY (sent as x-api-key) and
ADSBLOL_DAILY_BUDGET to the key's daily quota. If the key is rejected, ADSBLOL_FALLBACK_KEY (quota
ADSBLOL_FALLBACK_BUDGET) is used if set, then no key at all.
"""
from __future__ import annotations
import os, io, re, sys, csv, gzip, json, math, time, random, sqlite3, logging, argparse, threading, urllib.request, urllib.error
from collections import deque
from dataclasses import dataclass, replace
import numpy as np

from circles import HUB_CENTERS, TERMINAL_RADIUS_NM, CIRCLES, LAYOUT, read_demand
import anon
import area
from ladd import LaddGate
import adsbitalia
import layers as layers_mod

try:
    import swim_ingest as swim_mod
except ImportError:          # SWIM module optional
    swim_mod = None

# ----------------------------------------------------------------------------- config
API_URL = "https://api.adsb.lol/v2/lat/{lat:.4f}/lon/{lon:.4f}/dist/{r}"
BOX_URL = "https://api.adsb.lol/re-api/?box={s},{n},{w},{e}&jv2"   # undocumented, but answers like the v2 API
BOX = (area.SOUTH, area.NORTH, area.WEST, area.EAST)   # the lower 48 and 200 miles into Canada and Mexico, as the weather
BOX_RETRY_S = 3600.0                   # once the box query isn't accepted, poll circles this long before trying it again
BOX_TIMEOUT_S = 40.0                   # the lower 48 alone is about 3.7 MB (570 KB compressed)
BOX_GONE_CODES = (400, 403, 404, 405, 410)
BOX_MIN_S, BOX_MAX_S = 20.0, 900.0     # box queries never closer together or further apart than this
# Aircraft flying over the lower 48 by UTC hour, relative: the starting guess for TrafficCurve, from the
# server's daily traffic. Lowest around 10 UTC (5 am Eastern), a broad peak from mid-morning Eastern to evening Pacific.
TRAFFIC_PRIOR = (5.5, 5.0, 4.5, 4.0, 3.3, 2.5, 1.8, 1.3, 1.0, 0.9, 0.9, 1.1,
                 2.0, 3.0, 4.2, 5.2, 5.8, 6.0, 6.0, 6.0, 6.0, 6.0, 5.9, 5.7)
TRAFFIC_LEARN = 0.01                   # each box answer moves its hour of the curve this far toward what it saw
BOX_CHECK_S = 1.0                      # how often the age sum is added up while waiting for the next box query
AIRCRAFT_DB_URL = "https://github.com/wiedehopf/tar1090-db/raw/refs/heads/csv/aircraft.csv.gz"
CALL_HEX_MAX_AGE_S = 3 * 3600  # callsigns are reused: forget which aircraft flew one after this long
MAX_VR_FPM = 10000.0           # faster climbs or descents than this are data errors
MAX_GS_KT = 700.0              # faster over the ground than this is a data error: about an airliner in the
                               # strongest jet stream. Raise it once supersonic airliners (QSSTs) are flying.
# Slower limits for slower aircraft, by ICAO type: (kt over the ground, types). Each is the fastest of them at full
# cruise plus a strong tailwind. Types not listed, jets above all, get MAX_GS_KT.
GS_LIMITS = {
    "light single": (200.0, """C120 C140 C150 C152 C162 C170 C172 C72R C175 C177 C77R C180 C185 C206 C82S P28A P28B P28R P28T
        PA11 PA18 PA20 PA22 PA25 PA38 J3 J4 J5 AA1 AA5 DA20 DV20 DA40 BE23 BE24 BE19 CH7A CH7B CH60 HUSK ERCO L8 S108 M7 M5
        RV12 CRUZ PIAT NAVI SIRA FDCT EV97 BL8 ST75 DHC2 A5"""),
    "helicopter": (220.0, """R22 R44 R66 B06 B407 B429 B505 B412 B212 A109 A119 A139 A169 AS50 AS55 AS65 EC20 EC30 EC35 EC45 EC55
        BK17 H60 H500 HUCO S76 S92 S64 H46 H47 H64 EN28 EN48 G2CA"""),
    "fast piston": (300.0, """C182 C82R C82T T206 C210 T210 P210 SR20 SR22 S22T BE33 BE35 BE36 B36T M20P M20T PA24 PA32 P32R P32T
        PA46 COL3 COL4 AC11 RV4 RV6 RV7 RV8 RV9 RV10 RV14 PA23 PA27 PA30 PA31 PA34 PA44 AEST BE55 BE58 B58T BE76 BE95 C303
        C310 C320 C337 C340 C402 C404 C414 C421 DA42 DA62 P06T GA7 BN2P P68"""),
    "turboprop": (500.0, """PC12 TBM7 TBM8 TBM9 P46T M500 M600 M700 EPIC C208 C408 BE9L BE9T BE10 BE20 BE30 B350 B190 BE99 C425 C441
        AC90 MU2 PAY1 PAY2 PAY3 PAY4 SW2 SW3 SW4 P180 DHC3 DHC6 DHC7 DH8A DH8B DH8C DH8D AT43 AT45 AT46 AT72 AT75 AT76 SF34 SH36
        E110 E120 D328 JS31 JS32 JS41 C130 C30J P3 AT8T AT6T"""),
}
GS_LIMIT_BY_TYPE = {t: kt for kt, types in GS_LIMITS.values() for t in types.split()}
GS_LIMIT_BY_CATEGORY = {"A7": 220.0, "B1": 200.0, "B4": 200.0}   # type unknown: helicopter, glider, ultralight
SAME_PLANE_NM = 30.0           # two fixes this much further apart than MAX_GS_KT covers are two aircraft; generous,
                               # because some FAA positions are a minute or more older than they say
ADSB_JUMP_NM = 5.0             # the same between two ADS-B fixes, which are more exact: further than this has to be
                               # confirmed by a second report
MIN_SPEED_GAP_S = 5.0          # fixes closer together than this can't tell how fast an aircraft is going
LANDED_GRACE_S = 120.0         # keep an aircraft this long after its forecast landing (same as feed_server.py)
LOST_LOW_S = 90.0              # last seen this low next to an airport: assume it landed after this long
GROUND_COAST_S = 15.0          # taxiing aircraft are not moved further ahead than this
MAX_ALT_FT = 51000.0           # forecasts never climb above this (or above the reported altitude, if higher)
STATE_VERSION = 2
USER_AGENT = "adsb-forecaster/1.1 (personal, non-commercial)"
MIN_GAP_S = 20.0               # never two adsb.lol requests closer together than this, of any kind: retries,
                               # other keys and restarts included. No option goes below it.
PLAN_GAP_S = 22.0              # ... but expect this much when judging whether today's requests still fit: the loop's
                               # other work makes the real gap about 20.7 s, and restarts cost some too
START_INTERVAL_S = 20.0        # initial time between circle queries; tuned automatically afterwards
MIN_INTERVAL_S = MIN_GAP_S     # circles never faster than this (--min-interval can only raise it)
MAX_INTERVAL_S = 60.0
QUERY_JITTER_NM = 3.0          # Gaussian noise (std dev, NM) added to each query point; 0 = off
TIME_JITTER = 0.15             # Gaussian noise on the wait between queries (fraction of interval); 0 = off
DAILY_BUDGET = int(os.environ.get("ADSBLOL_DAILY_BUDGET") or 500)   # per UTC day; 500 = adsb.lol's keyless quota
FALLBACK_BUDGET = int(os.environ.get("ADSBLOL_FALLBACK_BUDGET") or 1000)   # the fallback key's daily quota
KEYLESS_BUDGET = 500
QUOTA_SPARE = 1                # requests of the daily quota never used
LAST_QUERY_BEFORE_RESET_S = 5.0    # the day's last request goes out this long before the quota resets (23:59:55 UTC)
REQUEST_LOG = "last_request.json"  # when the last request went out and how many today, written before each one
KEY_RETRY_S = 3600.0           # a rejected key is tried again after this long
LEARN_SHARE = 4                # score about 1 in this many past forecasts against the new positions
LEARN_BATCH = 2000             # forecasts are scored together once this many are waiting,
LEARN_WAIT_S = 60.0            # ... or this long after the first of them
LEARN_MIN = 50                 # ... but all of them when a batch has no more than this many
BUDGET_BURST = 20              # queries that can go out back to back when someone starts looking
DEMAND_PATH = "demand.json"    # written by feed_server.py: which circles people are viewing
MIN_REVISIT_S = 20.0           # never the same circle more than once per 20 s
INFO_SAVE_EVERY_S = 60.0
INFO_LIVE_S = 3600.0           # aircraft unseen this long keep their identity details but not their last live readings
INFO_MAX_AGE_S = 30 * 86400.0  # ... and unseen this long are forgotten
STATE_SAVE_EVERY_S = 30.0      # positions.json / public_positions.json (resume state, not read live)
FEED_EVERY_S = 5.0             # how often feed.npz (for feed_server.py) is rewritten
LAYERS_EVERY_S = 10.0          # ... and layers.npz (MSCLO Traffic): fixes, which don't age like positions do
FEED_LEADS = (0, 30, 60, 120, 180, 300, 450, 600, 750, 900, 1200, 1500, 1800)   # forecast path points (s after 'generated')
RADIUS_NM = 250
MAX_STALE_S = 15 * 60
PATH_MAX_S = FEED_LEADS[-1]    # forecast paths for display run this far ahead, whatever the age of the last fix
MAX_POS_AGE_S = 60
OBSERVED_MAX_S = 120.0         # aircraft without FAA route data: published at their last real position for this long,
                               # when not polling the box (with it, see observed_max_s)
OBSERVED_QUERY_SHARE = 1.05    # with the box: shown for this share of the time between queries, so not dropped before
                               # the next query has had its chance to refresh them
SWIM_PREFER_S = 15.0           # radar fix counted as an ADS-B fix this much older, until RadarModel has learned better
HIST_EVERY_S = 60.0            # keep one past state per minute for forecast scoring           # use a SWIM radar position over ADS-B only if this much newer
EARTH_NM = 3440.065
# Whether aircraft on the FAA's LADD list are published, from ADS-B data that never touched FAA data (AdsbOnly). Off
# unless the FAA has said that's allowed.
SHOW_LISTED = os.environ.get("SHOW_LISTED_AIRCRAFT", "").lower() in ("1", "true", "yes")
ITALIA_ADDED_S = 300.0         # aircraft count as added by ADSBItalia this long after its report; it takes 3.5 minutes to
                               # go round all the circles
STATUS_EVERY_S = 60.0          # status.json
COUNT_EVERY_S = 300.0          # aircraft counts kept for the status page: one every 5 minutes ...
STATUS_KEEP_S = 86400.0        # ... and queries and counts for this long

HUB_POINTS = np.array(list(HUB_CENTERS.values()))

PHASES = ("ground", "cruise", "climb_desc", "turning", "terminal", "route")
PRIOR = {
    "ground":     (0.05, 0.0005, 0.0),
    "cruise":     (0.20, 0.0020, 4e-6),
    "climb_desc": (0.30, 0.0040, 1e-5),
    "turning":    (0.30, 0.0100, 1.5e-5),
    "terminal":   (0.30, 0.0100, 2e-5),
    "route":      (0.20, 0.0020, 2e-6),   # en-route, following its flight plan route
}
LOST_WEIGHT = 3.0            # value of an untracked aircraft vs. a fully stale track (tuned in simulation)
TURN_DECAY_S = 45.0
ACCEL_DECAY_S = 60.0
EASE_S = 300.0               # how long an aircraft takes to settle from its own track onto its route (see ease)
STEP_S = 10.0


# ----------------------------------------------------------------------------- geometry
def haversine_nm(lat1, lon1, lat2, lon2):
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dp, dl = p2 - p1, np.radians(np.asarray(lon2) - np.asarray(lon1))
    a = np.sin(dp / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return 2 * EARTH_NM * np.arcsin(np.sqrt(np.clip(a, 0, 1)))


def destination(lat, lon, brg_deg, dist_nm):
    p1, l1, b = np.radians(lat), np.radians(lon), np.radians(brg_deg)
    d = np.asarray(dist_nm) / EARTH_NM
    p2 = np.arcsin(np.sin(p1) * np.cos(d) + np.cos(p1) * np.sin(d) * np.cos(b))
    l2 = l1 + np.arctan2(np.sin(b) * np.sin(d) * np.cos(p1), np.cos(d) - np.sin(p1) * np.sin(p2))
    fb = np.degrees(np.arctan2(np.sin(l2 - l1) * np.cos(p2),
                               np.cos(p1) * np.sin(p2) - np.sin(p1) * np.cos(p2) * np.cos(l2 - l1)))
    return np.degrees(p2), (np.degrees(l2) + 540) % 360 - 180, fb % 360


def wrap180(x):
    return (np.asarray(x) + 180.0) % 360.0 - 180.0


def bearing(lat1, lon1, lat2, lon2):
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(y, x)) % 360


# ----------------------------------------------------------------------------- tracks
@dataclass
class Track:
    hex: str                   # ICAO hex, or "~CALLSIGN" for SWIM-only flights ("~CALLSIGN#2" for a second one)
    t: float
    lat: float
    lon: float
    alt: float
    gs: float
    trk: float
    turn: float = 0.0
    vr: float = 0.0
    accel: float = 0.0
    sel_alt: float = float("nan")
    on_ground: bool = False
    flight: str = ""
    phase: str = "cruise"
    last_query_t: float = 0.0
    src: str = "adsb"          # "adsb" or "swim" (radar-derived)
    route: object = None       # swim_ingest.RoutePath when the aircraft is following its route
    end: float = math.inf      # forecast time of landing: nothing is forecast to fly past this
    land: tuple = None         # touchdown (lat, lon, elevation) when lined up with a runway; reached at 'end'
    dep: str = ""              # airports of the flight it is on, from its FAA flight plan ("" if unknown)
    arr: str = ""
    claimed: str = ""          # ICAO hex the FAA gives it, when another aircraft turned out to have that hex
    hist: list = None          # past states (one per HIST_EVERY_S) used to score long-horizon forecasts


def classify(tr: Track) -> str:
    if tr.on_ground or tr.gs < 50:
        return "ground"
    if tr.alt < 18000:
        if tr.alt < 10000 or haversine_nm(tr.lat, tr.lon, HUB_POINTS[:, 0], HUB_POINTS[:, 1]).min() < TERMINAL_RADIUS_NM:
            return "terminal"
    if tr.route is not None:
        return "route"
    if abs(tr.turn) > 0.5:
        return "turning"
    if abs(tr.vr) > 500:
        return "climb_desc"
    return "cruise"


def route_class(tr: Track) -> str:
    return "terminal" if tr.phase == "terminal" else "enroute"


def path_distance(gs, accel, h):
    """NM flown in h seconds starting at gs kt with decaying acceleration accel kt/s."""
    tau = ACCEL_DECAY_S
    return (gs * h + accel * tau * (h - tau * (1 - math.exp(-h / tau)))) / 3600.0


def path_distance_v(gs, accel, h):
    """path_distance for arrays."""
    tau = ACCEL_DECAY_S
    return (gs * h + accel * tau * (h - tau * (1 - np.exp(-h / tau)))) / 3600.0


def ease(lat, lon, trk, gs, routes, h):
    """Route positions h seconds after a fix, corrected for the way the aircraft was really going. A route path heads
    straight for the next fix, but an aircraft that isn't pointed at it doesn't swing round at once: it starts off on its
    own track, and settles onto the route over the next few minutes. Tuned on real flights (tools/replay_history.py)."""
    brg = np.radians(swim_mod.first_course(routes))
    t = np.radians(np.asarray(trk, float))
    dn, de = np.cos(t) - np.cos(brg), np.sin(t) - np.sin(brg)
    if np.ndim(h) == 2:
        gs, dn, de = np.asarray(gs, float).reshape(-1, 1), dn[:, None], de[:, None]
    nm = gs * h * np.exp(-(h / EASE_S) ** 2) / 3600.0
    return lat + dn * nm / 60.0, lon + de * nm / 60.0 / np.cos(np.radians(lat))


def altitude_v(alt, vr, sel, gnd, horizon):
    """Closed-form altitude after 'horizon' seconds (arrays; broadcasts, so one row per aircraft with
    one column per time works too)."""
    vr = np.where(gnd | (np.abs(vr) > MAX_VR_FPM), 0, vr)
    top = np.maximum(alt, MAX_ALT_FT)
    new_alt = alt + vr * horizon / 60.0
    has_sel = ~np.isnan(sel)
    cap = has_sel & (((vr > 0) & (alt <= sel) & (new_alt > sel)) | ((vr < 0) & (alt >= sel) & (new_alt < sel)))
    return np.clip(np.where(cap, sel, new_alt), 0, top)


def predict_many(tracks: list[Track], t_target: np.ndarray):
    """Predict lat, lon, alt for each track at its own target time (vectorised)."""
    n = len(tracks)
    if n == 0:
        z = np.zeros(0)
        return z, z, z
    lat = np.array([t.lat for t in tracks]); lon = np.array([t.lon for t in tracks])
    alt = np.array([t.alt for t in tracks]); gs = np.array([t.gs for t in tracks])
    trk = np.array([t.trk for t in tracks]); turn0 = np.array([t.turn for t in tracks])
    vr = np.array([t.vr for t in tracks]); acc0 = np.array([t.accel for t in tracks])
    sel = np.array([t.sel_alt for t in tracks]); gnd = np.array([t.on_ground for t in tracks])
    horizon = np.clip(t_target - np.array([t.t for t in tracks]), 0, MAX_STALE_S + PATH_MAX_S)
    horizon = np.where(gnd, np.minimum(horizon, GROUND_COAST_S), horizon)
    turn0 = np.where(gnd, 0, turn0); vr = np.where(gnd, 0, vr)
    vr = np.where(np.abs(vr) > MAX_VR_FPM, 0, vr)
    top = np.maximum(alt, MAX_ALT_FT)
    elapsed = np.zeros(n)
    while True:
        dt = np.minimum(STEP_S, horizon - elapsed)
        live = dt > 1e-6
        if not live.any():
            break
        tm = elapsed + dt / 2                                     # midpoint rates
        turn = turn0 * np.exp(-tm / TURN_DECAY_S)
        acc = acc0 * np.exp(-tm / ACCEL_DECAY_S)
        hdg = trk + turn * dt / 2
        spd = np.maximum(gs + acc * dt / 2, 0)
        nlat, nlon, nbrg = destination(lat, lon, hdg, spd * dt / 3600.0)
        lat = np.where(live, nlat, lat); lon = np.where(live, nlon, lon)
        # keep great-circle bearing change, plus the commanded turn for the second half step
        trk = np.where(live, (nbrg + turn * dt / 2) % 360, trk)
        gs = np.where(live, np.maximum(gs + acc * dt, 0), gs)
        # vertical: move toward selected altitude if heading that way, never below 0
        new_alt = alt + vr * dt / 60.0
        has_sel = ~np.isnan(sel)
        climb_cap = has_sel & (vr > 0) & (alt <= sel) & (new_alt > sel)
        desc_cap = has_sel & (vr < 0) & (alt >= sel) & (new_alt < sel)
        new_alt = np.where(climb_cap | desc_cap, sel, new_alt)
        vr = np.where(climb_cap | desc_cap, 0, vr)
        alt = np.where(live, np.clip(new_alt, 0, top), alt)
        elapsed = elapsed + dt
    return lat, lon, alt


def altitude_many(tracks: list[Track], t_target: np.ndarray):
    """Altitude part of predict_many, in closed form: the same result without stepping the horizontal
    motion. Used for aircraft whose position comes from their FAA route, where only the altitude of the
    dead-reckoning forecast is kept."""
    if not tracks:
        return np.zeros(0)
    alt = np.array([t.alt for t in tracks], float); vr = np.array([t.vr for t in tracks], float)
    sel = np.array([t.sel_alt for t in tracks], float); gnd = np.array([t.on_ground for t in tracks])
    horizon = np.clip(np.asarray(t_target, float) - np.array([t.t for t in tracks]), 0, MAX_STALE_S + PATH_MAX_S)
    return altitude_v(alt, vr, sel, gnd, horizon)


# ----------------------------------------------------------------------------- error model
class ErrorModel:
    """Per-phase forecast error vs. age (EWMA of err^2), plus a live A/B comparison of
    route-following vs. dead reckoning for aircraft that have a usable route."""
    BIN_S = 30
    NBINS = MAX_STALE_S // BIN_S + 1
    MIN_SAMPLES = 30
    AB_MIN = 100               # samples before the A/B result is trusted
    MAX_SIGMA = 5.0            # samples further off than this many sigma are dropped ...
    MAX_DROP_SHARE = 0.02      # ... unless this share of a bin's recent samples would be: then it's the forecasts
                               # that got worse, not a few bad samples, and sigma has to be free to grow

    def __init__(self):
        self.mse = {p: np.zeros(self.NBINS) for p in PHASES}
        self.n = {p: np.zeros(self.NBINS) for p in PHASES}
        # ab[class] = [mse_route, mse_dr, n]   (forecasts at least 60 s old)
        self.ab = {"enroute": [0.0, 0.0, 0], "terminal": [0.0, 0.0, 0]}
        # samples dropped as bad data: faster than its type can go, or more than MAX_SIGMA off
        self.dropped = {p: {"speed": 0, "sigma": 0} for p in PHASES}
        self.far_share = {p: np.zeros(self.NBINS) for p in PHASES}   # recent share beyond MAX_SIGMA

    def prior_sigma(self, phase, age):
        s0, a, b = PRIOR[phase]
        return s0 + a * age + b * age ** 2

    def _is_outlier(self, phase, i, err_nm):
        """More than MAX_SIGMA off, by the bin's own learned sigma. That is never taken as less than the prior,
        so dropping samples can't shrink the limit step by step until good ones are dropped too."""
        if self.n[phase][i] < self.MIN_SAMPLES:
            return False
        sigma = max(math.sqrt(self.mse[phase][i]), self.prior_sigma(phase, (i + 0.5) * self.BIN_S))
        far = err_nm > self.MAX_SIGMA * sigma
        share = self.far_share[phase]
        share[i] += 0.002 * (far - share[i])
        return bool(far and share[i] <= self.MAX_DROP_SHARE)

    def update(self, phase, age, err_nm):
        i = min(int(age // self.BIN_S), self.NBINS - 1)
        if self._is_outlier(phase, i, err_nm):
            self.dropped[phase]["sigma"] += 1
            return
        self.n[phase][i] += 1
        w = max(1.0 / self.n[phase][i], 0.01)
        self.mse[phase][i] += w * (err_nm ** 2 - self.mse[phase][i])

    def update_ab(self, cls, err_route, err_dr):
        a = self.ab[cls]
        a[2] += 1
        w = max(1.0 / a[2], 0.002)
        a[0] += w * (err_route ** 2 - a[0])
        a[1] += w * (err_dr ** 2 - a[1])

    def route_better(self, cls):
        r, d, n = self.ab[cls]
        return n < self.AB_MIN or r <= d * 1.05

    def curve(self, p):
        """Variance (NM^2) per age bin for phase p: learned where there is enough data,
        elsewhere the prior scaled to match the learned bins, forced non-decreasing."""
        centers = (np.arange(self.NBINS) + 0.5) * self.BIN_S
        prior = self.prior_sigma(p, centers) ** 2
        ok = self.n[p] >= self.MIN_SAMPLES
        if ok.any():
            scale = float(np.sum(self.mse[p][ok] * self.n[p][ok]) / np.sum(prior[ok] * self.n[p][ok]))
            c = np.where(ok, np.maximum(self.mse[p], 1e-4), prior * scale)
        else:
            c = prior
        return np.maximum.accumulate(c)

    def var(self, phases, ages):
        out = np.empty(len(ages))
        bins = np.minimum((np.asarray(ages) // self.BIN_S).astype(int), self.NBINS - 1)
        for p in PHASES:
            m = phases == p
            if m.any():
                out[m] = self.curve(p)[bins[m]]
        return out

    def summary(self):
        rows = []
        for p in PHASES:
            for mins in (1, 5, 10, 15):
                i = min(int(mins * 60 // self.BIN_S), self.NBINS - 1)
                if self.n[p][i] >= self.MIN_SAMPLES:
                    rows.append(f"{p}@{mins}m={math.sqrt(self.mse[p][i]):.2f}nm(n={int(self.n[p][i])})")
        for cls, (r, d, n) in self.ab.items():
            if n:
                rows.append(f"A/B {cls}: route {math.sqrt(r):.2f}nm vs DR {math.sqrt(d):.2f}nm (n={n})"
                            f"{'' if self.route_better(cls) else ' -> route-following OFF'}")
        return " ".join(rows) or "(not enough re-observations yet)"

    def to_json(self):
        return {"bins": {p: {"mse": self.mse[p].tolist(), "n": self.n[p].tolist()} for p in PHASES}, "ab": self.ab,
                "dropped": self.dropped}

    def from_json(self, d):
        bins = d.get("bins", d)          # version-1 files stored bins at top level
        for p, em in bins.items():
            if p in self.mse and len(em.get("mse", [])) == self.NBINS:
                self.mse[p] = np.array(em["mse"], float); self.n[p] = np.array(em["n"], float)
        for k, v in (d.get("ab") or {}).items():
            if k in self.ab and len(v) == 3:
                self.ab[k] = [float(v[0]), float(v[1]), int(v[2])]
        for p, v in (d.get("dropped") or {}).items():
            if p in self.dropped:
                self.dropped[p] = {k: int(v.get(k, 0)) for k in ("speed", "sigma")}


class RadarModel:
    """How far SWIM radar fixes are from the truth, per flight phase, measured against ADS-B fixes of the
    same aircraft taken at nearly the same moment (ADS-B position is accurate to tens of metres). Turned
    into an equivalent age: how old an ADS-B fix would be, by ErrorModel's error-vs-age curve, to be as
    wrong as a fresh radar fix."""
    PAIR_S = 5.0               # radar and ADS-B fixes this close in time are compared
    MAX_ERR_NM = 3.0           # further apart than this is more likely two aircraft than radar error
    MIN_SAMPLES = 100
    MAX_AGE_S = 120.0          # never counts a radar fix as worse than an ADS-B fix this old

    def __init__(self):
        self.mse = {p: 0.0 for p in PHASES}
        self.n = {p: 0 for p in PHASES}

    def update(self, phase, err_nm):
        if err_nm > self.MAX_ERR_NM:
            return
        self.n[phase] += 1
        w = max(1.0 / self.n[phase], 0.002)
        self.mse[phase] += w * (err_nm ** 2 - self.mse[phase])

    def variance(self, phase):
        """Radar error variance (NM^2) for the phase, or for all phases together, or None if too few."""
        if self.n[phase] >= self.MIN_SAMPLES:
            return self.mse[phase]
        total = sum(self.n.values())
        if total >= self.MIN_SAMPLES:
            return sum(self.mse[p] * self.n[p] for p in PHASES) / total
        return None

    def equivalent_age(self, phase, err: "ErrorModel") -> float:
        v = self.variance(phase)
        if v is None:
            return SWIM_PREFER_S
        # ADS-B error by age, compared as RMS error (in NM), which grows about steadily with age
        ys = np.sqrt(np.concatenate([[0.0], err.curve(phase)]))
        xs = np.concatenate([[0.0], (np.arange(err.NBINS) + 0.5) * err.BIN_S])
        keep = np.concatenate([[True], np.diff(ys) > 0])               # np.interp needs rising values
        return float(min(self.MAX_AGE_S, np.interp(math.sqrt(v), ys[keep], xs[keep])))

    def summary(self, err):
        rows = [f"{p} {math.sqrt(self.mse[p]):.2f}nm (n={self.n[p]}) = ADS-B {self.equivalent_age(p, err):.0f}s old"
                for p in PHASES if self.n[p]]
        return "radar vs ADS-B: " + (", ".join(rows) or "no pairs yet")

    def to_json(self):
        return {"mse": self.mse, "n": self.n}

    def from_json(self, d):
        for p in PHASES:
            if p in (d.get("n") or {}):
                self.mse[p], self.n[p] = float(d["mse"][p]), int(d["n"][p])


# ----------------------------------------------------------------------------- aircraft database
class AircraftDB:
    """Type, registration and LADD/PIA flags for ~650,000 airframes (tar1090-db, the same list adsb.lol uses).
    Covers aircraft that SWIM reports but adsb.lol hasn't shown us. Downloaded in the background, refreshed
    weekly, and kept in a small SQLite file so it takes almost no memory."""
    def __init__(self, path="aircraft_db.sqlite", url=AIRCRAFT_DB_URL):
        self.path, self.url = path, url
        self.con = None
        self.cache: dict = {}
        self.worker = None
        self.next_try = 0.0
        self._open()

    def _open(self):
        if os.path.exists(self.path):
            try:
                self.con = sqlite3.connect(self.path, check_same_thread=False)
                n = self.con.execute("SELECT COUNT(*) FROM ac").fetchone()[0]
                logging.info("aircraft database: %d aircraft", n)
            except sqlite3.Error as e:
                logging.warning("aircraft database unreadable (%s), downloading again", e)
                self.close()
                try:
                    os.remove(self.path)
                except OSError:
                    pass
        self.cache.clear()

    def close(self):
        if self.con is not None:
            self.con.close()
            self.con = None

    def build(self, raw: bytes):
        """Turn the downloaded aircraft.csv.gz into <path>.new."""
        new = self.path + ".new"
        if os.path.exists(new):
            os.remove(new)
        con = sqlite3.connect(new)
        con.execute("CREATE TABLE ac (hex TEXT PRIMARY KEY, r TEXT, t TEXT, flags INTEGER, rkey TEXT) WITHOUT ROWID")

        def rows():
            with gzip.open(io.BytesIO(raw), "rt", encoding="utf-8", errors="replace") as f:
                for line in f:
                    c = line.rstrip("\r\n").split(";")
                    if len(c) < 4 or len(c[0]) != 6:
                        continue
                    fl = sum(1 << i for i, x in enumerate(c[3][:4]) if x == "1")   # military, interesting, PIA, LADD
                    if c[1] or c[2] or fl:
                        yield c[0].lower(), c[1] or None, c[2] or None, fl, c[1].replace("-", "").upper() or None
        con.executemany("INSERT OR REPLACE INTO ac VALUES (?,?,?,?,?)", rows())
        con.execute("CREATE INDEX rk ON ac (rkey)")
        con.commit()
        n = con.execute("SELECT COUNT(*) FROM ac").fetchone()[0]
        con.close()
        if n < 100000:
            os.remove(new)
            raise ValueError(f"only {n} aircraft in the download")

    def _refresh(self):
        try:
            req = urllib.request.Request(self.url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=120) as r:
                self.build(r.read())
        except Exception as e:
            logging.warning("aircraft database download failed (%s); trying again in an hour", e)

    def housekeeping(self, now):
        if self.worker is not None:
            if self.worker.is_alive():
                return
            self.worker = None
            if os.path.exists(self.path + ".new"):
                self.close()
                os.replace(self.path + ".new", self.path)
                self._open()
        if now < self.next_try:
            return
        self.next_try = now + 3600
        if self.con is None or time.time() - os.path.getmtime(self.path) > 7 * 86400:
            self.worker = threading.Thread(target=self._refresh, daemon=True)
            self.worker.start()

    def _get(self, col, key):
        if self.con is None or not key:
            return None
        k = (col, key)
        if k not in self.cache:
            if len(self.cache) > 50000:
                self.cache.clear()
            row = self.con.execute(f"SELECT hex, r, t, flags FROM ac WHERE {col} = ?", (key,)).fetchone()
            self.cache[k] = {"hex": row[0], "r": row[1], "t": row[2], "dbFlags": row[3]} if row else None
        return self.cache[k]

    def by_hex(self, hx):
        return self._get("hex", hx)

    def by_reg(self, reg):
        return self._get("rkey", reg.replace("-", "").upper())


# ----------------------------------------------------------------------------- runways
class Runways:
    """Runway ends from the NASR files, used to work out when an aircraft lands."""
    def __init__(self, folder="nasr"):      # None: no runways
        ends, elev = {}, {}
        for fn in ("APT_BASE.csv", "APT_RWY_END.csv"):
            path = next((os.path.join(d, fn) for d, _, fs in os.walk(folder or "") if fn in fs), None)
            if path is None:
                continue
            with open(path, newline="", encoding="utf-8", errors="replace") as f:
                for r in csv.DictReader(f):
                    try:
                        if fn == "APT_BASE.csv":
                            elev[r["SITE_NO"]] = float(r["ELEV"])
                        else:
                            el = float(r["RWY_END_ELEV"] or elev.get(r["SITE_NO"], "x"))
                            ends.setdefault((r["SITE_NO"], r["RWY_ID"]), []).append(
                                (r["ARPT_ID"], float(r["LAT_DECIMAL"]), float(r["LONG_DECIMAL"]), el))
                    except (KeyError, ValueError):
                        continue
        rows = []
        for pair in ends.values():
            if len(pair) == 2:
                for a, b in (pair, pair[::-1]):
                    rows.append((a[0], a[1], a[2], a[3], bearing(a[1], a[2], b[1], b[2]),
                                 float(haversine_nm(a[1], a[2], b[1], b[2]))))
        self.apt = np.array([r[0] for r in rows])
        self.lat, self.lon, self.elev, self.brg, self.len = (np.array([r[k] for r in rows], float) for k in range(1, 6))
        self.max_elev = float(self.elev.max()) if len(self.elev) else 0.0
        self.index()
        if rows:
            logging.info("runways: %d runway ends", len(rows))
        elif folder is not None:
            logging.warning("no runway data (APT_RWY_END.csv) in %r: landings can't be forecast", folder)

    def index(self):
        """Sort the runway ends by latitude, so nearby() finds its latitude band by binary search."""
        o = np.argsort(self.lat, kind="stable")
        self.apt, self.lat, self.lon, self.elev, self.brg, self.len = (x[o] for x in (self.apt, self.lat, self.lon, self.elev, self.brg, self.len))

    def nearby(self, lat, lon, nm):
        """(indices, north nm, east nm) of runway ends within nm, measured from the aircraft."""
        w = nm / 60.0
        i = np.arange(np.searchsorted(self.lat, lat - w, side="right"), np.searchsorted(self.lat, lat + w, side="left"))
        n = (self.lat[i] - lat) * 60.0
        e = (self.lon[i] - lon) * 60.0 * math.cos(math.radians(lat))
        k = np.hypot(n, e) < nm
        return i[k], n[k], e[k]


def forecast_landing(tr: Track, rw: Runways, dep="", arr=""):
    """Set tr.end / tr.land: when, and if it is lined up with a runway where, the aircraft should land."""
    tr.end, tr.land = math.inf, None
    if tr.on_ground or tr.vr > 300 or not len(rw.lat):
        return
    # Every check below needs the aircraft within 8,000 ft of a runway's elevation, except a descent (vr < -200).
    if tr.vr >= -200 and tr.alt - rw.max_elev >= 8000:
        return
    dep, arr = (x[1:] if len(x) == 4 and x[0] == "K" else x for x in (dep or "", arr or ""))
    i, n, e = rw.nearby(tr.lat, tr.lon, 30.0)
    if not len(i):
        return
    if dep and dep != arr:                                 # taking off from here, not landing
        k = rw.apt[i] != dep
        i, n, e = i[k], n[k], e[k]
        if not len(i):
            return
    dist = np.hypot(n, e)
    hgt = tr.alt - rw.elev[i]
    gs = max(tr.gs, 40.0)
    # 1. On final approach or over the runway: aligned, close to the centerline, near or below a normal glide path
    b = np.radians(rw.brg[i])
    along = n * np.cos(b) + e * np.sin(b)                  # nm to the threshold (negative = past it)
    cross = np.abs(e * np.cos(b) - n * np.sin(b))
    ok = ((np.abs(wrap180(rw.brg[i] - tr.trk)) < 12) & (along < 12) & (along > -rw.len[i] - 0.3)
          & (cross < 0.25 + 0.04 * np.maximum(along, 0)) & (hgt < 600 + 380 * np.maximum(along, 0)) & (tr.gs < 230))
    if arr:                                                # passing over some other airport's runway
        ok &= (rw.apt[i] == arr) | (hgt < 300)
    if ok.any():
        j = np.nonzero(ok)[0]
        k = j[np.argmin(cross[j] + (rw.apt[i[j]] != arr) * 1.0)]
        r = i[k]
        touch = max(0.15, min(rw.len[r], 0.2 - along[k] if along[k] < 0 else 0.15))    # nm beyond the threshold
        la, lo, _ = destination(rw.lat[r], rw.lon[r], rw.brg[r], touch)
        tr.land = (float(la), float(lo), float(rw.elev[r]))
        tr.end = tr.t + max(along[k] + touch, 0.0) / gs * 3600
        return
    ends = []
    # 2. Very low next to an airport: if nothing more is heard, it landed
    if ((dist < 4) & (hgt < 1200)).any():
        ends.append(LOST_LOW_S)
    near = int(np.argmin(dist))
    home = np.nonzero(rw.apt[i] == arr)[0] if arr else []
    # 3. Close to its destination and not climbing: allow for a normal pattern, then it's down
    if len(home):
        k = home[np.argmin(dist[home])]
        near = int(k)
        if hgt[k] < 8000:
            ends.append(dist[k] * 1.6 / gs * 3600 + 240)
    # 4. A descent ends at the ground (unless it levels off first)
    el = rw.elev[i[near]]
    if tr.vr < -200 and not (el + 300 < tr.sel_alt < tr.alt):
        ends.append(max(tr.alt - el, 0) / -tr.vr * 60)
    if ends:
        tr.end = tr.t + float(min(ends))


N_NUMBER = re.compile(r"N[1-9][0-9]{0,4}[A-Z]{0,2}")
AIRLINE_CALL = anon.AIRLINE_CALL


try:                                     # optional: a faster JSON encoder for the feed header
    import orjson
    def _plain(o):
        if isinstance(o, np.generic):
            return o.item()
        raise TypeError(type(o).__name__)
    def dumps(obj) -> bytes:
        return orjson.dumps(obj, default=_plain, option=orjson.OPT_SERIALIZE_NUMPY)
except ImportError:
    def dumps(obj) -> bytes:
        return json.dumps(obj, separators=(",", ":")).encode()


def sane_vr(vr, limit=MAX_VR_FPM):
    """Vertical rates no aircraft holds are data glitches: treat as level."""
    return float(vr) if abs(vr) <= limit else 0.0


def speed_between(old, t, lat, lon):
    """Ground speed (kt) from the last fix to a new one, for reports without a speed. The new fix can be only
    moments after the last, or even before it when that was a radar fix: then, and when the answer is
    impossible, the last known speed is kept. The limit is MAX_GS_KT for every type: some jets are listed as
    helicopters or light singles, and their forecasts shouldn't be slowed for it."""
    dt = t - old.t
    if dt >= MIN_SPEED_GAP_S:
        gs = float(haversine_nm(old.lat, old.lon, lat, lon)) / dt * 3600
        if gs <= MAX_GS_KT:
            return gs
    return min(old.gs, MAX_GS_KT)


def same_plane(tr, t, lat, lon, spare_nm=SAME_PLANE_NM):
    """Whether one aircraft could have been at both the track's last fix and this one."""
    near = spare_nm / 100.0                            # degrees
    if abs(lat - tr.lat) < near and abs(lon - tr.lon) < near:    # nearly always, and much quicker: within 0.85 spare_nm
        return True
    reach = MAX_GS_KT * abs(t - tr.t) / 3600.0 + spare_nm
    return float(haversine_nm(tr.lat, tr.lon, lat, lon)) <= reach


# ----------------------------------------------------------------------------- aircraft info
class AircraftInfo:
    """Per-aircraft details keyed by ICAO hex, merged from every API response."""
    # Mostly-static identity fields: keep the latest non-empty value.
    STATIC = ("r", "t", "desc", "ownOp", "year", "category", "dbFlags")
    # Changing fields: keep the latest value as reported.
    DYNAMIC = ("flight", "squawk", "emergency", "type", "version", "nic", "nac_p", "nac_v", "sil", "sil_type",
               "gva", "sda", "nic_baro", "rc", "alert", "spi", "nav_qnh", "nav_altitude_mcp", "nav_altitude_fms",
               "nav_heading", "nav_modes", "mach", "ias", "tas", "oat", "tat", "wd", "ws", "roll",
               "mag_heading", "true_heading", "alt_baro", "alt_geom", "gs", "track", "baro_rate", "geom_rate",
               "lat", "lon", "rssi", "messages", "mlat", "tisb")
    _DYN = frozenset(DYNAMIC)
    _LIVE = _DYN - {"flight"}        # dropped by trim(); the callsign is needed after a restart (see run())
    HISTORY = ("flight", "squawk")   # keep the last few distinct values with first-seen times
    HISTORY_LEN = 10
    FLAG_BITS = {1: "military", 2: "interesting", 4: "pia", 8: "ladd"}

    def __init__(self):
        self.db: dict[str, dict] = {}

    @classmethod
    def flag_names(cls, flags):
        return [n for b, n in cls.FLAG_BITS.items() if flags and int(flags) & b] or None

    @staticmethod
    def public_flags(names):
        """Without the two that say the owner doesn't want to be identified."""
        return [f for f in names or [] if f not in ("ladd", "pia")] or None

    def get(self, hx):
        return self.db.get(hx, {})

    def update(self, hx, a: dict, t: float):
        rec = self.db.get(hx)
        if rec is None:
            rec = self.db[hx] = {"first_seen": t, "history": {}}
        rec["last_seen"] = t
        for k in self.STATIC:
            v = a.get(k)
            if v not in (None, "", []):
                rec[k] = v.strip() if isinstance(v, str) else v
        dyn = self._DYN
        for k, v in a.items():                          # only the fields the message has (fewer than DYNAMIC)
            if k in dyn:
                rec[k] = v.strip() if isinstance(v, str) else v
        for k in self.HISTORY:
            v = a.get(k)
            v = v.strip() if isinstance(v, str) else v
            if v:
                h = rec["history"].setdefault(k, [])
                if not h or h[-1][0] != v:
                    h.append([v, t])
                    del h[:-self.HISTORY_LEN]

    def trim(self, now):
        """Keep only identity details for aircraft not seen lately, and forget those not seen for a month.
        LADD aircraft are never forgotten: the flag is what keeps them out of the public feed."""
        for hx, rec in list(self.db.items()):
            age = now - rec.get("last_seen", 0)
            if age > INFO_MAX_AGE_S and not int(rec.get("dbFlags") or 0) & 8:
                del self.db[hx]
            elif age > INFO_LIVE_S and not self._LIVE.isdisjoint(rec):
                self.db[hx] = {k: v for k, v in rec.items() if k not in self._LIVE}    # a new, smaller dict

    def load(self, path):
        try:
            with open(path) as f:
                self.db = json.load(f).get("aircraft", {})
            logging.info("loaded info for %d aircraft from %s", len(self.db), path)
        except FileNotFoundError:
            pass
        except (OSError, json.JSONDecodeError) as e:
            logging.warning("could not read %s (%s); starting with empty aircraft info", path, e)

    def save(self, path):
        tmp = path + ".tmp"
        recs = list(self.db.items())
        with open(tmp, "wb") as f:                      # in parts: the whole file as one string is tens of MB
            f.write(b'{"generated":%s,"count":%d,"aircraft":{' % (repr(time.time()).encode(), len(recs)))
            for a in range(0, len(recs), 500):
                part = json.dumps(dict(recs[a:a + 500]), separators=(",", ":")).encode()
                f.write((b"," if a else b"") + part[1:-1])
            f.write(b"}}")
        os.replace(tmp, path)



# ----------------------------------------------------------------------------- polling rate
class RateController:
    """Finds the fastest polling interval the API tolerates while keeping 429s rare.

    - Success: every PROBE_EVERY successes, shorten the interval 5% (probe faster).
      If the interval is far above the known-safe level (e.g. after a block), shrink
      20% every 5 successes instead, so it recovers in minutes rather than hours.
    - First 429 after a success, at a normal polling rate: that is the rate limit.
      Lengthen the interval 1.5x, remember the failing interval ("bad"), and don't
      probe below 1.15 x bad for a hold period. Hitting the same limit again doubles
      the hold (10 min -> 20 -> ... up to 8 h), so re-checks become rare.
    - Repeated 429s, or a 429 while already polling slowly (>= BLOCK_S): the API is
      temporarily blocking us, not rate-limiting us. Pause with exponential backoff
      (30 s, 60 s, ... up to 15 min) and leave the rate-limit estimate untouched.
    - Honors Retry-After when the server sends it.
    """
    PROBE_EVERY = 20
    HOLD_START_S = 600.0
    HOLD_MAX_S = 8 * 3600.0
    BLOCK_S = 20.0
    BLOCK_PAUSE_MAX_S = 900.0

    def __init__(self, start=START_INTERVAL_S, floor=MIN_INTERVAL_S, ceiling=MAX_INTERVAL_S):
        self.interval, self.floor, self.ceiling = start, floor, ceiling
        self.bad = None
        self.bad_until = 0.0
        self.hold = self.HOLD_START_S
        self.streak = 0
        self.pause_until = 0.0
        self.last_ok = True
        self.blocked_n = 0
        self.hist = deque(maxlen=2000)     # (time, was_429)

    def safe_floor(self, now):
        if self.bad is not None and now < self.bad_until:
            return max(self.floor, self.bad * 1.15)
        return self.floor

    def ok(self, now):
        self.hist.append((now, 0))
        self.last_ok = True
        self.blocked_n = 0
        self.streak += 1
        fl = self.safe_floor(now)
        known = max(self.floor, self.bad * 1.15 if self.bad is not None else START_INTERVAL_S)
        fast = self.interval > 2 * known        # far slower than any rate we know works: catch up quickly
        if self.streak >= (5 if fast else self.PROBE_EVERY):
            self.streak = 0
            new = self.interval * (0.8 if fast else 0.95)
            self.interval = max(new, min(self.interval, fl))

    def throttled(self, now, retry_after=None):
        self.hist.append((now, 1))
        self.streak = 0
        if self.last_ok and self.interval < self.BLOCK_S:
            # a genuine rate-limit observation
            if self.bad is not None and abs(self.interval - self.bad) <= 0.3 * self.bad:
                self.hold = min(self.hold * 2, self.HOLD_MAX_S)
            else:
                self.hold = self.HOLD_START_S
            self.bad = self.interval
            self.bad_until = now + self.hold
            self.interval = min(self.ceiling, self.interval * 1.5)
            self.pause_until = now + (retry_after if retry_after else 2 * self.interval)
        else:
            # temporarily blocked: back off the pause, keep the rate estimate
            self.blocked_n += 1
            pause = min(30.0 * 2 ** (self.blocked_n - 1), self.BLOCK_PAUSE_MAX_S)
            self.pause_until = now + max(pause, retry_after or 0)
        self.last_ok = False

    def server_error(self, now):
        self.streak = 0
        self.pause_until = now + 30

    def rate_429(self, now, window=3600):
        h = [x for t, x in self.hist if now - t <= window]
        return (sum(h) / len(h)) if h else 0.0

    def status(self, now):
        s = (f"interval {self.interval:.2f}s ({60 / self.interval:.1f}/min), "
             f"429 rate last hour {100 * self.rate_429(now):.2f}%")
        if self.bad is not None:
            left = max(0.0, self.bad_until - now)
            s += (f", rate limit seen at {self.bad:.2f}s (won't go below {self.bad * 1.15:.2f}s for "
                  f"{left / 60:.0f} more min)" if left else f", last limit seen at {self.bad:.2f}s (hold expired)")
        if self.blocked_n:
            s += f", BLOCKED: {self.blocked_n} consecutive 429s, next try in {max(0, self.pause_until - now):.0f}s"
        return s

    def to_json(self):
        return {"interval": self.interval, "bad": self.bad, "bad_until": self.bad_until, "hold": self.hold}

    def from_json(self, d):
        self.interval = min(max(float(d.get("interval", self.interval)), self.floor), self.ceiling)
        self.bad = d.get("bad")
        self.bad_until = float(d.get("bad_until", 0))
        self.hold = float(d.get("hold", self.HOLD_START_S))
        if self.bad is not None and self.bad >= self.BLOCK_S:
            # saved by the earlier version during a block: not a real rate limit, discard it
            self.bad, self.bad_until, self.hold = None, 0.0, self.HOLD_START_S
        if self.bad is None and self.interval > START_INTERVAL_S:
            self.interval = START_INTERVAL_S


class QueryBudget:
    """Keeps adsb.lol queries within a daily quota (counted per UTC day, as adsb.lol does).

    A token bucket refilled at (queries left today) / (seconds left today), holding at most BUDGET_BURST:
    when someone starts looking, the first queries go out quickly, then they are spread out. Queries not
    used while nobody is looking raise the rate for the rest of the day. Every attempt counts, including
    ones answered with an error, since the server counts them too.

    QUOTA_SPARE of the quota is never used, and the last of the rest is kept for LAST_QUERY_BEFORE_RESET_S
    before midnight, so nothing is left over when the count resets (see must_send and hold)."""

    def __init__(self, limit=DAILY_BUDGET, burst=BUDGET_BURST, clock=time.time):
        self.limit, self.burst = int(limit), float(burst)
        self.day = int(clock() // 86400)
        self.used = 0
        self.tokens = self.burst
        self.t = clock()

    @property
    def usable(self) -> int:
        return max(1, self.limit - QUOTA_SPARE)

    def last_send(self, now) -> float:
        """When the day's last request should go out."""
        return (now // 86400 + 1) * 86400 - LAST_QUERY_BEFORE_RESET_S

    def _roll(self, now):
        day = int(now // 86400)
        if day != self.day:
            self.day, self.used = day, 0
        rate = max(0, self.usable - self.used) / max(60.0, self.last_send(now) - now)
        self.tokens = min(self.burst, self.tokens + max(0.0, now - self.t) * rate)
        self.t = now

    def available(self, now) -> bool:
        if self.limit <= 0:
            return True
        self._roll(now)
        return self.used < self.usable and self.tokens >= 1.0

    def left(self, now) -> int:
        """Queries left to send today, ignoring the burst limit."""
        self._roll(now)
        return max(0, self.usable - self.used)

    def must_send_at(self, now) -> float:
        """The latest the next request can go out for all of today's to fit in, PLAN_GAP_S apart. inf if none are left."""
        left = self.left(now) if self.limit > 0 else 0
        return self.last_send(now) - PLAN_GAP_S * (left - 1) if left else math.inf

    def must_send(self, now) -> bool:
        """Waiting any longer would leave some of today's quota unused."""
        return now >= self.must_send_at(now)

    def hold(self, now) -> bool:
        """Only the day's last request is left, and it isn't time for it yet."""
        return self.limit > 0 and self.left(now) == 1 and now < self.last_send(now)

    def spend(self, now):
        if self.limit <= 0:
            return
        self._roll(now)
        self.used += 1
        self.tokens = max(0.0, self.tokens - 1.0)

    def status(self, now):
        if self.limit <= 0:
            return f"{self.used} queries today (no daily limit)"
        left = self.left(now)
        if not left:
            return f"{self.used}/{self.limit} queries today, none left until 00:00 UTC"
        gap = max(MIN_GAP_S, (self.last_send(now) - now) / left)
        return f"{self.used}/{self.limit} queries today, about 1 per {gap:.0f} s from now"

    def to_json(self):
        return {"day": self.day, "used": self.used}

    def from_json(self, d):
        if int(d.get("day", -1)) == self.day:
            self.used = int(d.get("used", 0))


class TrafficCurve:
    """How fast the age sum grows at each time of the UTC day (in aircraft: each one whose position a box
    query would refresh adds one second of age per second), learned between whole-country answers.

    Starts as TRAFFIC_PRIOR, scaled to the first measurement; each one then nudges its own hour. Read between
    hour centres by straight lines, so query spacing changes smoothly."""

    def __init__(self):
        self.w = [float(v) for v in TRAFFIC_PRIOR]
        self.calibrated = False

    def at(self, t) -> float:
        x = (t % 86400) / 3600 - 0.5
        i = math.floor(x); f = x - i
        return self.w[i % 24] * (1 - f) + self.w[(i + 1) % 24] * f

    def until_midnight(self, t, step=300.0) -> float:
        """Traffic summed (aircraft x seconds) from t to the end of its UTC day."""
        end = (t // 86400 + 1) * 86400
        total, s = 0.0, t
        while s < end:
            d = min(step, end - s)
            total += self.at(s + d / 2) * d
            s += d
        return total

    def sqrt_until(self, t, end, step=300.0) -> float:
        """The square root of traffic, summed over seconds from t to end."""
        total, s = 0.0, t
        while s < end:
            d = min(step, end - s)
            total += math.sqrt(self.at(s + d / 2)) * d
            s += d
        return total

    def learn(self, t, n):
        if n <= 0:
            return
        if not self.calibrated:
            k = n / self.at(t)
            self.w = [v * k for v in self.w]
            self.calibrated = True
            return
        h = int(t % 86400 // 3600)
        self.w[h] += TRAFFIC_LEARN * (n - self.w[h])

    def to_json(self):
        return {"w": [round(v, 1) for v in self.w], "calibrated": self.calibrated}

    def from_json(self, d):
        w = d.get("w")
        if isinstance(w, list) and len(w) == 24 and all(isinstance(v, (int, float)) and v > 0 for v in w):
            self.w, self.calibrated = [float(v) for v in w], bool(d.get("calibrated"))


@dataclass
class Access:
    """One way of using the adsb.lol API: a key (or none) with its own daily quota."""
    name: str                              # used in logs and saved state; the key itself never is
    key: str
    budget: QueryBudget
    rejected_until: float = 0.0


def api_access(clock=time.time):
    """The configured key, then the fallback key, then no key: the first one not rejected is used."""
    key, fallback = ((os.environ.get(k) or "").strip() for k in ("ADSBLOL_API_KEY", "ADSBLOL_FALLBACK_KEY"))
    if not key:
        return [Access("no key", "", QueryBudget(DAILY_BUDGET, clock=clock))]
    out = [Access("main key", key, QueryBudget(DAILY_BUDGET, clock=clock))]
    if fallback and fallback != key:
        out.append(Access("fallback key", fallback, QueryBudget(FALLBACK_BUDGET, clock=clock)))
    return out + [Access("no key", "", QueryBudget(KEYLESS_BUDGET, clock=clock))]


# ----------------------------------------------------------------------------- forecaster
@dataclass
class Candidate:
    name: str
    lat: float
    lon: float
    last_t: float = -1e9
    new_rate: float = 0.02
    last_attempt: float = -1e9
    expected: float = -1.0


class Forecaster:
    def __init__(self, fetch=None, clock=time.time, swim=None, min_interval=MIN_INTERVAL_S, fetch_box=None, gate=None,
                 runways=None, italia=None):
        self.tracks: dict[str, Track] = {}
        self.err = ErrorModel()
        self.radar = RadarModel()
        self.radar_ages = {p: SWIM_PREFER_S for p in PHASES}   # RadarModel.equivalent_age, refreshed each minute
        self.radar_ages_t = -1e9
        self.query_log = deque()               # (time, "box" or "circle", answered) for the last 24 hours
        self.count_log = deque()               # (time, by ADS-B, by radar) every COUNT_EVERY_S for the last 24 hours
        self.to_learn, self.learn_since = [], 0.0      # (past state, new fix) pairs waiting to be scored
        self.clock = clock
        self.fetch = fetch or self._fetch_http
        self.fetch_box = fetch_box or self._fetch_box_http
        self.use_box = True                    # poll the whole area in one request (see BOX_URL)
        self.box_every_s = 0.0                 # 0 = spread the current key's daily quota evenly over the day
        self.box_next = 0.0                    # when the next box query is due
        self.box_off_until = 0.0               # box query not accepted: circles until then
        self.traffic = TrafficCurve()
        self.box_last = None                   # when the last box answer came, and the aircraft in it
        self.box_seen: set = set()
        self.age_area = 0.0                    # age-seconds summed since the last box answer
        self.age_t = 0.0                       # ... up to this time
        self.age_sum = 0.0                     # ... where the age sum then was
        self.box_cand = Candidate("US", (BOX[0] + BOX[1]) / 2, (BOX[2] + BOX[3]) / 2)
        # the query circles (see circles.py); hub terminal areas each sit wholly inside one of them
        self.cands = [Candidate(k, la, lo) for k, (la, lo) in CIRCLES.items()]
        self.rate = RateController(floor=max(MIN_GAP_S, min_interval))
        self.access = api_access(clock)
        self.api = self.access[0]              # the one in use
        self.last_request = -math.inf          # when the last request to adsb.lol went out, whatever it was
        self.request_log = ""                  # file that keeps it across restarts, set by run()
        self.italia = italia                   # adsbitalia.Source or None
        self.italia_new = 0                    # aircraft it showed us that weren't tracked, since the last log line
        self.italia_fix: dict[str, float] = {} # aircraft -> the time of its fix, where ADSBItalia gave us the newest
        self.demand_path = DEMAND_PATH         # "" = poll everywhere, as before demand weighting
        self.demand: dict = {}
        self._demand_warned = False
        self.info = AircraftInfo()
        self.swim = swim                       # swim_ingest.SwimFusion or None
        self.gate = gate                       # ladd.LaddGate: which aircraft are listed, and keeps them out of the FAA data
        self.gate_version = -1                 # its version when the tracks were last checked against it
        self.unconfirmed: dict[str, Track] = {}    # ICAO address -> an ADS-B fix its track couldn't have reached
        self.uids: dict[str, str] = {}         # track key -> its ICAO-registration-type identifier (see uid)
        self.call_hex: dict[str, tuple] = {}   # callsign -> (hex, time), learned from ADS-B
        self.db = None                         # AircraftDB, set by run()
        self.runways = runways or Runways(swim.cfg["nasr_dir"] if swim is not None else "nasr")
        self.anon = anon.Anonymizer(clock=clock)   # makes the public ids; given a file to keep its salt in at startup
        self.adsb_only = None if isinstance(self, AdsbOnly) else AdsbOnly(clock)     # the listed aircraft
        if self.adsb_only is not None:
            self.set_anon(self.anon)
        self.show_listed = SHOW_LISTED         # publish them, from ADS-B alone
        self.layers = None if isinstance(self, AdsbOnly) else layers_mod.Layers(self, sys.modules[__name__])    # the MSCLO Traffic feed
        self.layers_path = ""                  # where to write it, set at startup
        self.query_jitter_nm = QUERY_JITTER_NM
        self.time_jitter = TIME_JITTER

    # -- identity
    def hex_for(self, callsign, now):
        """Aircraft flying a callsign, when SWIM doesn't give its address."""
        hx, t = self.call_hex.get(callsign, (None, 0))
        if hx and now - t <= CALL_HEX_MAX_AGE_S:
            return hx
        if self.db is not None and N_NUMBER.fullmatch(callsign):       # the callsign is the registration
            rec = self.db.by_reg(callsign)
            return rec["hex"] if rec else None
        return None

    def identity(self, tr: Track) -> dict:
        """What we know about the airframe: live ADS-B details, then the aircraft database, then the flight plan."""
        inf = self.info.get(tr.hex)
        swim_only = tr.hex.startswith("~")
        rec = None
        if self.db is not None:
            if not swim_only:
                rec = self.db.by_hex(tr.hex)
            elif N_NUMBER.fullmatch(tr.flight):                # the callsign is the registration
                rec = self.db.by_reg(tr.flight)
        out = dict(inf)
        if rec:
            out["r"], out["t"] = inf.get("r") or rec["r"], inf.get("t") or rec["t"]
            out["dbFlags"] = int(inf.get("dbFlags") or 0) | rec["dbFlags"]
        if tr.claimed:                       # it may be the aircraft with that hex after all: keep it hidden if that one is
            claimed = (self.db.by_hex(tr.claimed) if self.db is not None else None) or {}
            out["dbFlags"] = int(out.get("dbFlags") or 0) | (
                (int(claimed.get("dbFlags") or 0) | int(self.info.get(tr.claimed).get("dbFlags") or 0)) & 8)
        out["known"] = bool(rec or inf.get("r") or inf.get("t"))
        if not out.get("t") and self.swim is not None:
            fp = self.swim.plan_for(None if swim_only else tr.hex, tr.flight)
            if fp is not None and fp.actype:
                out["t"] = fp.actype
        if inf and tr.t - inf.get("last_seen", 0) > 900:      # squawk etc. from an earlier flight
            for k in ("squawk", "emergency"):
                out.pop(k, None)
        return out

    def uid(self, tr: Track, ident: dict) -> str:
        """Identifier made of the ICAO address, registration and type: "a1b2c3-N301DN-A321", with "?" for what
        isn't known. An aircraft without an address of its own has its callsign there ("~WJA2963-?-B38M").
        It stays as first given for as long as the aircraft is tracked, whatever is learned later."""
        u = self.uids.get(tr.hex)
        if u is None:
            reg = (ident.get("r") or "").replace("-", "").upper()
            u = self.uids[tr.hex] = f"{tr.hex}-{reg or '?'}-{ident.get('t') or '?'}"
        return u

    def public_call(self, flight, reg):
        """The call sign as published: None when it could be a registration."""
        return anon.public_call(flight, reg)

    def set_anon(self, a):
        """The same ids on both sides."""
        self.anon = self.adsb_only.anon = a

    # -- two aircraft under one ICAO address
    def _claim(self, hx, flight, src) -> int:
        """How well an aircraft's own details back its claim to an ICAO address: 3 = it broadcasts it itself,
        2 = its callsign is that airframe's registration, 1 = its flight plan has that airframe's type."""
        if src == "adsb":
            return 3
        rec = (self.db.by_hex(hx) if self.db is not None else None) or self.info.get(hx)
        if flight and flight == (rec.get("r") or "").replace("-", "").upper():
            return 2
        actype = getattr(self.swim.plan_for(None, flight), "actype", "") if self.swim is not None else ""
        return 1 if actype and actype == rec.get("t") else 0

    def _own_key(self, flight, t, lat, lon):
        """Key for an aircraft tracked by callsign: "~TFC", or "~TFC#2" when "~TFC" is somewhere else."""
        key, k = "~" + flight, 1
        while key in self.tracks and not same_plane(self.tracks[key], t, lat, lon):
            k += 1
            key = f"~{flight}#{k}"
        return key

    def _evict(self, hx):
        """Move the track at an ICAO address to a key of its own: the address is another aircraft's."""
        old = self.tracks.pop(hx)
        old.hex, old.claimed = self._own_key(old.flight or hx, old.t, old.lat, old.lon), hx
        old.__dict__.pop("_feed", None)
        self.tracks[old.hex] = old
        self.uids.pop(hx, None)

    def _radar_key(self, fp, now):
        """(track key, ICAO address it claims but that is another aircraft's, or "") for a radar position."""
        t, lat, lon = fp.pos_t, fp.pos_lat, fp.pos_lon
        hx = fp.hex or self.hex_for(fp.callsign, now)
        if not hx:
            return self._own_key(fp.callsign, t, lat, lon), ""
        old = self.tracks.get(hx)
        if old is None or same_plane(old, t, lat, lon):
            return hx, ""
        if self._claim(hx, fp.callsign, "swim") > self._claim(hx, old.flight, old.src):
            self._evict(hx)
            return hx, ""
        by_call = self.hex_for(fp.callsign, now)           # the address its callsign was last seen with on ADS-B
        other = self.tracks.get(by_call) if by_call != hx else None
        if other is not None and same_plane(other, t, lat, lon):
            return by_call, ""
        return self._own_key(fp.callsign, t, lat, lon), hx

    def max_gs(self, hx, flight="") -> float:
        """The fastest this aircraft could cover the ground (kt), from its type: see GS_LIMITS."""
        inf = self.info.get(hx)
        t = inf.get("t")
        if not t and self.db is not None and not hx.startswith("~"):
            t = (self.db.by_hex(hx) or {}).get("t")
        if not t and self.swim is not None:
            t = getattr(self.swim.plan_for(None if hx.startswith("~") else hx, flight), "actype", None)
        if t:
            return GS_LIMIT_BY_TYPE.get(t, MAX_GS_KT)
        return GS_LIMIT_BY_CATEGORY.get(inf.get("category"), MAX_GS_KT)

    # -- API
    @property
    def budget(self) -> QueryBudget:
        return self.api.budget

    def select_access(self, now):
        """Use the first key that isn't currently rejected."""
        api = next((a for a in self.access if now >= a.rejected_until), self.access[-1])
        if api is not self.api:
            logging.warning("adsb.lol: now using %s (%s)", api.name, api.budget.status(now))
            self.api = api

    def can_request(self, now) -> bool:
        """At least MIN_GAP_S since the last request."""
        if self.last_request > now:                # the clock was set back: count the gap from here
            self.last_request = now
        return now - self.last_request >= MIN_GAP_S

    def _count_request(self):
        """Call right before every request to adsb.lol. The file is written first, so a crash can't forget it."""
        t = self.clock()
        self.budget.spend(t)
        self.last_request = t
        if self.request_log:
            try:
                self._write(self.request_log, {"t": t, "budgets": {a.name: a.budget.to_json() for a in self.access}})
            except OSError as e:
                logging.warning("could not write %s: %s", self.request_log, e)

    def load_request_log(self, path):
        """Resume the gap and today's counts. With no usable file, assume a request went out just now."""
        self.request_log, self.last_request = path, self.clock()
        try:
            with open(path) as f:
                d = json.load(f)
            t = float(d["t"])
            for a in self.access:
                b = (d.get("budgets") or {}).get(a.name) or {}
                if int(b.get("day", -1)) == a.budget.day:
                    a.budget.used = max(a.budget.used, int(b.get("used", 0)))
            self.last_request = t
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            logging.warning("could not read %s (%s)", path, e)

    def _fetch_http(self, lat, lon):
        return self._get(API_URL.format(lat=lat, lon=lon, r=RADIUS_NM), 15)

    def _fetch_box_http(self):
        s, n, w, e = BOX
        return self._get(BOX_URL.format(s=s, n=n, w=w, e=e), BOX_TIMEOUT_S)

    def _get(self, url, timeout):
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "gzip"}
        if self.api.key:
            headers["x-api-key"] = self.api.key
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                body = gzip.decompress(body)
        return json.loads(body.decode())

    # -- prediction (dead reckoning + route following)
    def use_route(self, tr: Track) -> bool:
        return tr.route is not None and self.err.route_better(route_class(tr))

    def predict(self, trs, t_target, force=None):
        """force=None: best method per aircraft; 'dr' or 'route' to force one (for A/B)."""
        t_target = np.asarray(t_target, float)
        if force == "dr":
            return predict_many(trs, t_target)
        # Dead reckoning (stepped, the expensive part) only for aircraft that use it. Aircraft on their
        # route take their position from the route and only the altitude, which has a closed form.
        n = len(trs)
        if force == "route":
            on_route = np.fromiter((tr.route is not None for tr in trs), bool, n)
        else:
            ok = {c: self.err.route_better(c) for c in ("enroute", "terminal")}
            on_route = np.fromiter((tr.route is not None and ok["terminal" if tr.phase == "terminal" else "enroute"]
                                    for tr in trs), bool, n)
        dr, rt = np.nonzero(~on_route)[0], np.nonzero(on_route)[0]
        lat, lon, alt = np.zeros(n), np.zeros(n), np.zeros(n)
        if len(dr):
            lat[dr], lon[dr], alt[dr] = predict_many([trs[i] for i in dr], t_target[dr])
        if len(rt):
            sub = [trs[i] for i in rt]
            alt[rt] = altitude_many(sub, t_target[rt])
            h = np.clip(t_target[rt] - np.array([tr.t for tr in sub]), 0, MAX_STALE_S + PATH_MAX_S)
            dist = path_distance_v(np.array([tr.gs for tr in sub]), np.array([tr.accel for tr in sub]), h)
            routes, gs = [tr.route for tr in sub], np.array([tr.gs for tr in sub])
            la, lo = swim_mod.along_many(routes, dist)
            lat[rt], lon[rt] = ease(la, lo, [tr.trk for tr in sub], gs, routes, h)
        self._glide(trs, t_target, lat, lon, alt)
        return lat, lon, alt

    @staticmethod
    def _glide(trs, t_target, lat, lon, alt):
        """Aircraft lined up with a runway: down the glide path, then stopped on the runway.
        t_target and the outputs are one row per aircraft (one column per time, or a single time)."""
        idx = [i for i, tr in enumerate(trs) if tr.land is not None]
        if not idx:
            return
        sub = [trs[i] for i in idx]
        t0 = np.array([tr.t for tr in sub]); end = np.array([tr.end for tr in sub])
        if lat.ndim == 2:
            t0, end = t0[:, None], end[:, None]
        f = np.clip((t_target[idx] - t0) / np.maximum(end - t0, 1e-3), 0.0, 1.0)
        land = np.array([tr.land for tr in sub], float)
        for out, now_v, k in ((lat, [tr.lat for tr in sub], 0), (lon, [tr.lon for tr in sub], 1), (alt, [tr.alt for tr in sub], 2)):
            a = np.array(now_v, float); b = land[:, k]
            if lat.ndim == 2:
                a, b = a[:, None], b[:, None]
            out[idx] = a + (b - a) * f

    def has_faa_path(self, tr: Track) -> bool:
        """True when the aircraft is following an FAA (SWIM) flight-plan route: the only case in which a
        forecast is published for it."""
        return tr.route is not None

    def report_predict(self, trs, t_target):
        """Positions for publication. Aircraft with FAA route data are moved along their route (and down
        the glide path when lined up with a runway); every other aircraft stays at its last real position.
        No straight-line extrapolation is ever published."""
        lat = np.array([t.lat for t in trs], float)
        lon = np.array([t.lon for t in trs], float)
        alt = np.array([t.alt for t in trs], float)
        faa = [i for i, tr in enumerate(trs) if self.has_faa_path(tr)]
        if faa:
            sub = [trs[i] for i in faa]
            plat, plon, palt = self.predict(sub, np.asarray(t_target, float)[faa], force="route")
            lat[faa], lon[faa], alt[faa] = plat, plon, palt
        return lat, lon, alt

    def report_leads(self, trs, now, leads):
        """report_predict for every aircraft at each time now + leads: arrays of shape (aircraft, leads).
        Each aircraft's data is gathered once, not once per lead."""
        n, L = len(trs), len(leads)
        lat = np.repeat(np.array([t.lat for t in trs], float)[:, None], L, 1)
        lon = np.repeat(np.array([t.lon for t in trs], float)[:, None], L, 1)
        alt = np.repeat(np.array([t.alt for t in trs], float)[:, None], L, 1)
        idx = np.nonzero(np.fromiter((self.has_faa_path(tr) for tr in trs), bool, n))[0]
        if len(idx):
            sub = [trs[i] for i in idx]
            T = now + np.asarray(leads, float)[None, :]
            t0 = np.array([tr.t for tr in sub])[:, None]
            h = np.clip(T - t0, 0, MAX_STALE_S + PATH_MAX_S)
            g = lambda k: np.array([getattr(tr, k) for tr in sub], float)[:, None]
            alt[idx] = altitude_v(alt[idx][:, :1], g("vr"), g("sel_alt"), np.array([tr.on_ground for tr in sub])[:, None], h)
            routes = [tr.route for tr in sub]
            la, lo = swim_mod.along_many(routes, path_distance_v(g("gs"), g("accel"), h))
            lat[idx], lon[idx] = ease(la, lo, [tr.trk for tr in sub], g("gs"), routes, h)
            sl, so, sa = lat[idx], lon[idx], alt[idx]
            self._glide(sub, np.broadcast_to(T, (len(sub), L)), sl, so, sa)
            lat[idx], lon[idx], alt[idx] = sl, so, sa
        return lat, lon, alt

    # -- scheduling
    def choose_query(self, now: float, anywhere=False):
        """The circle to query now, or None. anywhere: also those nobody is looking at."""
        demand = {} if anywhere else self.demand
        by_demand = bool(self.demand_path) and not anywhere
        # Circles that may be queried now: viewed recently (when demand weighting is on) and not just polled.
        # Checked first, because scoring every aircraft is expensive and there is often nothing to score for.
        if not any((not by_demand or c.name in demand) and now - c.last_attempt >= MIN_REVISIT_S
                   for c in self.cands):
            return None
        trs = list(self.tracks.values())
        clat = np.array([c.lat for c in self.cands]); clon = np.array([c.lon for c in self.cands])
        gain = np.zeros(len(self.cands))
        inside = np.zeros(len(self.cands))
        if trs:
            plat, plon, _ = self.predict(trs, np.full(len(trs), now))
            ages = np.array([now - t.t for t in trs])
            phases = np.array([t.phase for t in trs])
            g = np.maximum(self.err.var(phases, ages) - self.err.var(phases, np.full(len(trs), 5.0)), 0)
            d = haversine_nm(plat[None, :], plon[None, :], clat[:, None], clon[:, None])
            within = d < RADIUS_NM - 5
            gain = within @ g
            inside = within.sum(1)
        # an untracked aircraft is worth as much as a track that has gone the full stale time
        # (uses the learned error curve once there is enough data, so the two stay comparable)
        lost_var = float(self.err.var(np.array(["cruise"]), np.array([float(MAX_STALE_S)]))[0]) * LOST_WEIGHT
        since = np.array([min(now - c.last_t, MAX_STALE_S) for c in self.cands])
        rates = np.array([c.new_rate for c in self.cands])
        expected = np.array([c.expected if c.expected >= 0 else 300.0 for c in self.cands])
        gain = gain + (np.maximum(expected - inside, 0) + rates * since) * lost_var
        gain = gain * (1 + 1e-6 * np.random.rand(len(gain)))
        if by_demand:
            # Only where people are looking, however much a query elsewhere would help the forecasts.
            w = np.array([demand.get(c.name, 0.0) for c in self.cands])
            gain = np.where(np.array([c.name in demand for c in self.cands]), gain * (1.0 + np.log1p(w)), -np.inf)
        recent = np.array([now - c.last_attempt < MIN_REVISIT_S for c in self.cands])
        gain[recent] = -np.inf
        if not np.isfinite(gain).any():
            return None
        return self.cands[int(np.argmax(gain))]

    # -- LADD
    def _strip_listed(self):
        """When another aircraft turns out to be listed, or FAA data has to stop being used: remove what FAA data
        gave the tracks so far."""
        gate = self.gate
        if gate is None or gate.version == self.gate_version:
            return
        self.gate_version = gate.version
        for key, tr in list(self.tracks.items()):
            if gate.open and not gate.faa_listed(tr.hex, tr.flight):
                continue
            if tr.src == "swim" or gate.listed(tr.hex, callsign=tr.flight):    # the next ADS-B report starts it afresh
                del self.tracks[key]                                           # in adsb_only
                gate.late += gate.open and (tr.src == "swim" or tr.route is not None)
            elif tr.route is not None or tr.dep or tr.arr:
                tr.route, tr.dep, tr.arr = None, "", ""
                tr.phase = classify(tr)
                tr.__dict__.pop("_feed", None)
                gate.late += gate.open
        self.to_learn = [(a, b) for a, b in self.to_learn if gate.open and not gate.faa_listed(b.hex, b.flight)]

    def _split(self, ac, t_now, now):
        """Sends the listed aircraft in an adsb.lol answer to adsb_only, and returns the others."""
        if self.gate is None:
            return ac
        listed, others = [], []
        for a in ac:
            (listed if self.gate.saw_adsb(a, t_now) else others).append(a)
        self._strip_listed()                               # those only now known to be listed
        for a in listed:
            self.info.db.pop(a["hex"], None)
            if self.layers is not None:
                self.layers.adsb.drop(a["hex"])
        for a in others:
            self.adsb_only.tracks.pop(a.get("hex"), None)  # no longer listed
        self.adsb_only.ingest(Candidate("listed", 0.0, 0.0), {"now": t_now * 1000, "ac": listed}, now)
        return others

    def listed_with_faa_data(self) -> int:
        """Listed aircraft still on this side, which has FAA data, after _strip_listed: 0 unless something is wrong. For
        the hourly check in ladd_log.jsonl. Looks again if another turned out to be listed meanwhile: FAA messages
        keep arriving on their own threads."""
        for _ in range(5):
            self._strip_listed()
            n = self._count_listed()
            if not n or self.gate.version == self.gate_version:
                break
        return n

    def _count_listed(self) -> int:
        n = sum(1 for tr in self.tracks.values() if self.gate.listed(tr.hex, callsign=tr.flight) or (
            (tr.src == "swim" or tr.route is not None or tr.dep or tr.arr) and self.gate.faa_listed(tr.hex, tr.flight)))
        return n + (self.swim.store.listed_count() if self.swim is not None else 0)

    # -- SWIM helpers
    def _attach_route(self, tr: Track):
        """Connect a new fix to its flight plan: route, assigned altitude and expected landing."""
        self._attach_routes([(tr, self._attach_plan(tr))])

    def _attach_routes(self, pairs):
        """The same for many (track, flight plan) pairs at once: matching routes in one batch is much cheaper."""
        if self.swim is not None:
            paths = self.swim.paths_for_plans([(fp, tr.lat, tr.lon, tr.trk, tr.on_ground) for tr, fp in pairs])
            for (tr, _), p in zip(pairs, paths):
                tr.route = p
        for tr, fp in pairs:
            forecast_landing(tr, self.runways, fp.dep if fp else "", fp.arr if fp else "")
            if fp is None or (fp.hex and fp.hex != tr.hex and not tr.hex.startswith("~")):
                tr.dep = tr.arr = ""                       # no plan, or another aircraft using the callsign
            else:
                tr.dep, tr.arr = self.swim.store.airports(fp, time.time(), tr.route is not None)

    def _attach_plan(self, tr: Track):
        """The track's flight plan, or None; fills in the assigned altitude."""
        if self.swim is None or swim_mod is None:
            return None
        if self.gate is not None and self.gate.faa_listed(tr.hex, tr.flight):
            return None        # it uses a listed aircraft's call sign, so it may be that aircraft under another address
        fp = self.swim.plan_for(None if tr.hex.startswith("~") else tr.hex, tr.flight)
        if fp is None:
            return None
        if math.isnan(tr.sel_alt) and fp.assigned_alt:
            tr.sel_alt = float(fp.assigned_alt)
        if not fp.hex and not tr.hex.startswith("~"):
            self.swim.store.upsert(fp.callsign, hex=tr.hex)
        return fp

    def merge_swim(self, now):
        """Use radar-derived SWIM positions for flights whose ADS-B data is older."""
        if self.swim is None:
            return 0
        n = 0
        samples = []
        batch = {}                                         # key -> (new track, its flight plan, previous track)

        def flush():
            self._attach_routes([(tr, plan) for tr, plan, _ in batch.values()])
            for key, (tr, _, old) in batch.items():
                tr.phase = classify(tr)
                self._carry_hist(old, tr, samples)
                self.tracks[key] = tr
            batch.clear()

        for fp in self.swim.store.recent_positions(now):
            if batch and (fp.hex or self.hex_for(fp.callsign, now)) in batch:
                flush()                                    # two callsigns for one address: finish the first one
            key, claimed = self._radar_key(fp, now)
            if key in batch:
                flush()
            old = self.tracks.get(key)
            if not key.startswith("~"):
                anon = self.tracks.get("~" + fp.callsign)  # same flight, tracked before we knew its address
                if anon is not None and same_plane(anon, fp.pos_t, fp.pos_lat, fp.pos_lon):
                    del self.tracks[anon.hex]
                    old = old or anon
            if old is not None and old.src == "adsb" and not old.on_ground and abs(fp.pos_t - old.t) <= RadarModel.PAIR_S:
                # the same aircraft seen by radar and ADS-B at nearly the same moment: how far off is radar?
                d = fp.pos_t - old.t
                plat, plon, _ = destination(old.lat, old.lon, old.trk, old.gs * d / 3600)
                self.radar.update(old.phase, float(haversine_nm(plat, plon, fp.pos_lat, fp.pos_lon)))
            if old is not None and fp.pos_t <= old.t + (self.radar_age(old.phase) if old.src == "adsb" else 1):
                continue                                   # keep the (more accurate) ADS-B fix
            trk = fp.pos_trk
            if trk is None and old is not None and fp.pos_t - old.t > 5:
                trk = bearing(old.lat, old.lon, fp.pos_lat, fp.pos_lon)
            gs = fp.pos_gs if fp.pos_gs is not None else (old.gs if old else None)
            if trk is None or gs is None:
                continue
            alt = fp.pos_alt if fp.pos_alt is not None else (old.alt if old else 0.0)
            vr = self._swim_vr(old, fp)
            tr = Track(key, fp.pos_t, fp.pos_lat, fp.pos_lon, alt, gs, trk, 0.0, vr, 0.0,
                       float(fp.assigned_alt) if fp.assigned_alt else float("nan"), False,
                       fp.callsign, last_query_t=now, src="swim", claimed=claimed)
            batch[key] = (tr, self._attach_plan(tr), old)
            n += 1
        flush()
        self._learn(samples)
        return n

    @staticmethod
    def _swim_vr(old, fp):
        """Vertical rate from radar altitudes. They come in 100 ft steps every ~12 s, so one step between two
        reports would look like 500 ft/min: compare over at least 20 s, and ignore a single step."""
        if old is None or fp.pos_alt is None or old.on_ground:
            return 0.0
        dt = fp.pos_t - old.t
        if old.src == "swim" and dt >= 10 and abs(fp.pos_alt - old.alt) < 50:
            return 0.0                                     # levelled off
        refs = [old] + list(reversed(old.hist or []))
        ref = next((h for h in refs if 20 <= fp.pos_t - h.t <= 150 and not h.on_ground), None)
        if ref is None:
            return sane_vr(old.vr) if dt <= 150 else 0.0
        d = fp.pos_alt - ref.alt
        return sane_vr(d / (fp.pos_t - ref.t) * 60) if abs(d) > 100 else 0.0

    # -- learning from re-observations
    def _carry_hist(self, old, tr, samples):
        """Queue (past_state, new_fix) pairs for scoring and update tr's state history.
        Short ages come from the previous fix; long ages from the once-a-minute history,
        so 5-15 min forecast skill is measured even when positions arrive every few seconds."""
        if old is None:
            tr.hist = [replace(tr, hist=None)]
            return
        hist = [h for h in (old.hist or []) if tr.t - h.t <= MAX_STALE_S]
        if 10 <= tr.t - old.t < HIST_EVERY_S:
            samples.append((old, tr))
        if not hist or tr.t - hist[-1].t >= HIST_EVERY_S:
            samples.extend((h, tr) for h in hist if tr.t - h.t >= 10)
            hist.append(replace(tr, hist=None))
        tr.hist = hist

    SPEED_MARGIN_NM = 1.0      # position and timestamp errors, which matter most over a few seconds

    def _learn(self, samples):
        """Score past forecasts against new positions, in large batches: many small ones cost far more.
        Samples no real flight could give are left out: where getting from the old fix to the new one, or to
        the forecast, takes more speed than its type of aircraft has (max_gs)."""
        if samples and not self.to_learn:
            self.learn_since = self.clock()
        self.to_learn += samples
        if not self.to_learn or (len(self.to_learn) < LEARN_BATCH and self.clock() - self.learn_since < LEARN_WAIT_S):
            return
        samples, self.to_learn = self.to_learn, []
        if len(samples) > LEARN_MIN:                       # an unbiased share is enough, and much cheaper
            samples = samples[random.randrange(LEARN_SHARE)::LEARN_SHARE]
        olds = [o for o, _ in samples]
        tt = np.array([n.t for _, n in samples])
        tlat = np.array([n.lat for _, n in samples]); tlon = np.array([n.lon for _, n in samples])
        plat, plon, _ = self.predict(olds, tt)
        errs = haversine_nm(plat, plon, tlat, tlon)
        olat = np.array([o.lat for o in olds]); olon = np.array([o.lon for o in olds])
        limit = np.array([self.max_gs(o.hex, o.flight) for o in olds])
        reach = limit * (tt - np.array([o.t for o in olds])) / 3600.0 + self.SPEED_MARGIN_NM
        possible = (haversine_nm(olat, olon, tlat, tlon) <= reach) & (haversine_nm(olat, olon, plat, plon) <= reach)
        for o, t1, e, ok in zip(olds, tt, errs, possible):
            if ok:
                self.err.update(o.phase, t1 - o.t, float(e))
            else:
                self.err.dropped[o.phase]["speed"] += 1
        # A/B: for states that had a route, score both methods on the same truth
        idx = [i for i, o in enumerate(olds) if o.route is not None and tt[i] - o.t >= 60 and possible[i]]
        if idx:
            sub = [olds[i] for i in idx]
            ra, ro, _ = self.predict(sub, tt[idx], force="route")
            da, do, _ = self.predict(sub, tt[idx], force="dr")
            er = haversine_nm(ra, ro, tlat[idx], tlon[idx]); ed = haversine_nm(da, do, tlat[idx], tlon[idx])
            for o, a1, b1 in zip(sub, er, ed):
                self.err.update_ab(route_class(o), float(a1), float(b1))

    def _confirmed(self, hx, old, t, lat, lon) -> bool:
        """False for an ADS-B fix the track couldn't have reached, until a second, later one agrees with it: old
        and garbled positions come through now and then, looking new. A position repeated exactly doesn't count
        as a second one unless the aircraft is on the ground, because old positions do repeat."""
        if same_plane(old, t, lat, lon, ADSB_JUMP_NM if old.src == "adsb" else SAME_PLANE_NM):
            self.unconfirmed.pop(hx, None)
            return True
        first = self.unconfirmed.get(hx)
        if first is not None:
            if t <= first.t + 0.5:                         # the same report again
                return False
            moved = (lat, lon) != (first.lat, first.lon)
            if (moved or first.on_ground) and same_plane(first, t, lat, lon, ADSB_JUMP_NM):
                del self.unconfirmed[hx]
                return True
        return False

    # -- ingest
    def ingest(self, cand: Candidate, data: dict, now: float):
        t_now = data.get("now", now * 1000) / 1000.0
        ac = data.get("ac") or []
        total = len(ac)
        ac = self._split(ac, t_now, now)
        new = 0
        to_learn = []
        updated = []
        if self.layers is not None:
            self.layers.adsb.add(ac, t_now)
        for a in ac:
            hx = a.get("hex")
            if hx:
                self.info.update(hx, a, t_now)
            flight = (a.get("flight") or "").strip().upper()
            if hx and flight:
                self.call_hex[flight] = (hx, t_now)
            lat, lon = a.get("lat"), a.get("lon")
            seen_pos = a.get("seen_pos")
            if hx and flight:
                anon = self.tracks.get("~" + flight)       # SWIM-only placeholder now seen on ADS-B
                if anon is not None and (lat is None or lon is None or same_plane(anon, t_now - float(seen_pos or 0), lat, lon)):
                    del self.tracks[anon.hex]
            if not hx or lat is None or lon is None or seen_pos is None or seen_pos > MAX_POS_AGE_S:
                continue
            t_fix = t_now - float(seen_pos)
            old = self.tracks.get(hx)
            alt_raw = a.get("alt_baro", a.get("alt_geom"))
            on_ground = alt_raw == "ground"
            if old is not None and not (old.src == "adsb" and t_fix <= old.t + 0.5) \
                    and not self._confirmed(hx, old, t_fix, lat, lon):
                held = self.unconfirmed.get(hx)
                if held is None or t_fix > held.t + 0.5:
                    self.unconfirmed[hx] = Track(hx, t_fix, float(lat), float(lon), 0.0, 0.0, 0.0, on_ground=on_ground)
                old.last_query_t = t_now
                continue
            if old is not None and old.src == "swim" and not same_plane(old, t_fix, lat, lon):
                self._evict(hx)                            # radar put another aircraft under this one's address
                old = None
            # ADS-B is more accurate than radar-derived SWIM positions: it replaces a SWIM fix
            # unless that fix is newer by more than radar's equivalent age.
            if old is not None and (t_fix <= old.t + 0.5 if old.src == "adsb" else t_fix < old.t - self.radar_age(old.phase)):
                old.last_query_t = t_now
                continue
            alt = 0.0 if on_ground else float(alt_raw) if alt_raw is not None else old.alt if old else 0.0
            gs, trk = a.get("gs"), a.get("track", a.get("true_heading"))
            if gs is None or trk is None:
                if old is None:
                    continue
                gs = speed_between(old, t_fix, lat, lon) if gs is None else gs
                if trk is None:
                    trk = bearing(old.lat, old.lon, lat, lon) if t_fix - old.t >= MIN_SPEED_GAP_S else old.trk
            vr = sane_vr(a.get("geom_rate", a.get("baro_rate")) or 0.0)
            sel = a.get("nav_altitude_fms", a.get("nav_altitude_mcp"))
            turn = a.get("track_rate")
            accel = 0.0
            if old is not None and 5 <= t_fix - old.t <= 120:
                dtt = t_fix - old.t
                if turn is None:
                    turn = float(wrap180(float(trk) - old.trk)) / dtt
                accel = min(3.0, max(-3.0, (float(gs) - old.gs) / dtt))
            turn = min(6.0, max(-6.0, float(turn or 0.0)))
            tr = Track(hx, t_fix, float(lat), float(lon), alt, float(gs), float(trk), turn, float(vr),
                       accel, float(sel) if sel is not None else float("nan"), on_ground, flight,
                       last_query_t=t_now)
            self._attach_route(tr)
            tr.phase = classify(tr)
            if old is None:
                new += 1
            self._carry_hist(old, tr, to_learn)
            updated.append(tr)
        self._learn(to_learn)
        for tr in updated:
            self.tracks[tr.hex] = tr
        if cand.last_t > 0:
            interval = max(min(now - cand.last_t, MAX_STALE_S), MIN_REVISIT_S)
            cand.new_rate += 0.3 * (new / interval - cand.new_rate)
        cand.expected = len(ac) if cand.expected < 0 else cand.expected + 0.5 * (len(ac) - cand.expected)
        cand.last_t = now
        return total, new

    def expire(self, now):
        for hx in [h for h, t in self.tracks.items() if now - t.t > MAX_STALE_S or now > t.end + LANDED_GRACE_S]:
            del self.tracks[hx]
        for k in [k for k in self.uids if k not in self.tracks]:
            del self.uids[k]
        for k in [k for k in self.unconfirmed if k not in self.tracks]:
            del self.unconfirmed[k]

    # -- reporting
    def snapshot(self, now, lead_s: float = 0.0):
        self._strip_listed()                               # any that turned out to be listed since the last look
        trs = list(self.tracks.values())
        if not trs:
            return []
        t = now + lead_s
        plat, plon, palt = self.report_predict(trs, np.full(len(trs), t))
        ages = np.array([t - x.t for x in trs])
        sig = np.sqrt(self.err.var(np.array([x.phase for x in trs]), ages))
        out = []
        for x, la, lo, al, ag, s in zip(trs, plat, plon, palt, ages, sig):
            if ag > MAX_STALE_S or t > x.end + LANDED_GRACE_S:
                continue
            inf = self.identity(x)
            out.append({"id": self.uid(x, inf), "hex": None if x.hex.startswith("~") else x.hex, "flight": x.flight,
                        "type": inf.get("t"), "reg": inf.get("r"), "squawk": inf.get("squawk"),
                        "flags": AircraftInfo.flag_names(inf.get("dbFlags")), "known": inf["known"],
                        "lat": round(float(la), 5), "lon": round(float(lo), 5),
                        "alt_ft": int(al), "gs_kt": round(x.gs), "track": round(x.trk, 1),
                        "phase": x.phase, "age_s": round(float(ag), 1), "sigma_nm": round(float(s), 2),
                        "route_following": self.has_faa_path(x), "forecast": self.has_faa_path(x),
                        "source": x.src,
                        "fix": {"key": x.hex, "claimed": x.claimed, "t": x.t, "lat": x.lat, "lon": x.lon, "alt": x.alt, "gs": x.gs,
                                "trk": x.trk, "turn": x.turn, "vr": x.vr, "accel": x.accel,
                                "sel_alt": None if math.isnan(x.sel_alt) else x.sel_alt,
                                "on_ground": x.on_ground, "src": x.src}})
        return out

    def blocked(self, rec) -> bool:
        """LADD aircraft must not be displayed or distributed."""
        flags = rec.get("flags") or []
        if "ladd" in flags:
            return True
        # Not in any aircraft list, so its LADD status can't be checked: show airline flights only.
        if not rec.get("known", True) and not AIRLINE_CALL.fullmatch((rec.get("flight") or "").strip()):
            return True
        return bool(self.gate and self.gate.listed(rec.get("hex"), rec.get("reg"), rec.get("flight")))

    def public_snapshot(self, snap, observed_max=OBSERVED_MAX_S):
        pub = []
        for r in snap:
            if self.blocked(r):
                continue
            if not r.get("forecast") and r.get("age_s", 0) > observed_max:
                continue                                   # no FAA data and no recent report: not shown
            q = {k: v for k, v in r.items() if k not in ("fix", "source", "known", "reg")}
            q["id"] = self.anon.id(r["id"])
            q["hex"] = q["id"] if r.get("hex") else None
            q["flight"] = self.public_call(r.get("flight"), r.get("reg"))
            q["squawk"] = anon.public_squawk(r.get("squawk"))
            q["flags"] = AircraftInfo.public_flags(q.get("flags"))
            pub.append(q)
        return pub

    def public_doc(self, now, lead_s, snap):
        """public_positions.json: put together from the two sides like feed_data."""
        omax = self.observed_max_s(now)
        self.anon.roll(now)
        pub = self.public_snapshot(snap, omax)
        if self.show_listed:
            pub += self.adsb_only.public_snapshot(self.adsb_only.snapshot(now, lead_s), omax)
        return {"generated": now, "lead_s": lead_s, "attribution": self.credit(), "aircraft": pub}

    def feed_data(self, now):
        """The public traffic feed. The two sides meet here and nowhere else: this side, which has FAA data and no
        listed aircraft, then, only if show_listed is on, the listed ones from adsb_only."""
        self._strip_listed()                               # any that turned out to be listed since the last look
        omax = self.observed_max_s(now)
        self.anon.roll(now)
        meta, P, S = self._feed_arrays(now, omax)
        if self.show_listed:
            m2, P2, S2 = self.adsb_only._feed_arrays(now, omax)
            meta, P, S = meta + m2, np.concatenate([P, P2]), np.concatenate([S, S2])
        head = {"generated": now, "anonymous": True, "leads": list(FEED_LEADS), "max_stale": MAX_STALE_S, "path_max": PATH_MAX_S,
                "observed_max": round(omax, 1),
                "attribution": self.credit() + ". Forecast positions only where FAA route data exists; "
                               "otherwise last reported positions. Not for navigation.",
                "aircraft": meta}
        return head, P, S

    def _feed_arrays(self, now, observed_max=OBSERVED_MAX_S):
        """This side's part of the feed: LADD aircraft removed, each aircraft with a forecast path sampled at
        FEED_LEADS so feed_server.py can answer for any time in the next 15 min and draw paths up to
        30 min ahead. Returns (per-aircraft details, P[n, leads, 3] = lat/lon/alt, S[n, leads] = sigma NM)."""
        trs = []
        recs = []
        listing = (self.gate.version if self.gate is not None else None, self.anon.version)
        for tr in self.tracks.values():
            if now - tr.t > MAX_STALE_S or now > tr.end + LANDED_GRACE_S:
                continue
            if not self.has_faa_path(tr) and now - tr.t > observed_max:
                continue                                   # no FAA data and no recent report: not shown
            # A track is replaced by a new object on every fix, so what's derived from it (identity, LADD
            # check, the details sent) is worked out once per fix, not once per feed.
            c = tr.__dict__.get("_feed")
            if c is None or c[0] != listing:
                inf = self.identity(tr)
                flags = AircraftInfo.flag_names(inf.get("dbFlags"))
                rec = {"hex": tr.hex, "reg": inf.get("r"), "flight": tr.flight, "flags": flags, "known": inf["known"]}
                fc = self.has_faa_path(tr)
                i = self.anon.id(self.uid(tr, inf))
                m = None if self.blocked(rec) else {
                    "id": i,
                    # Not an ICAO address: clients written for adsb.lol's format skip aircraft without this field
                    "hex": None if tr.hex.startswith("~") else i,
                    "flight": self.public_call(tr.flight, inf.get("r")), "t": inf.get("t"), "desc": inf.get("desc"),
                    "squawk": anon.public_squawk(inf.get("squawk")), "category": inf.get("category"),
                    "emergency": inf.get("emergency"), "flags": AircraftInfo.public_flags(flags),
                    "gs": round(tr.gs, 1), "track": round(tr.trk, 1), "vr": round(tr.vr), "ground": tr.on_ground,
                    "phase": tr.phase, "route": fc, "age": 0.0, "dep": tr.dep or None, "arr": tr.arr or None,
                    # fc: forecast along FAA route data. False: "p" holds the last real position at every lead.
                    "fc": fc, "arrive": None}
                c = tr.__dict__["_feed"] = (listing, m)
            if c[1] is None:
                continue
            trs.append(tr)
            recs.append(c[1])
        L = len(FEED_LEADS)
        n = len(trs)
        P = np.zeros((n, L, 3)); S = np.zeros((n, L))
        meta = []
        if trs:
            leads = np.asarray(FEED_LEADS, float)
            plat, plon, palt = self.report_leads(trs, now, leads)
            ages = now + leads[None, :] - np.array([tr.t for tr in trs])[:, None]
            phases = np.repeat(np.array([tr.phase for tr in trs]), L)
            sig = np.sqrt(self.err.var(phases, ages.ravel())).reshape(n, L)
            sig *= np.maximum(ages / MAX_STALE_S, 1.0)      # errors are only measured up to 15 min: extend the trend
            # the same precision as the JSON feed always had: 5 decimals of a degree (~1 m), whole feet, 0.01 NM
            P[:, :, 0], P[:, :, 1], P[:, :, 2] = np.round(plat, 5), np.round(plon, 5), np.trunc(palt)
            S[:] = np.round(sig, 2)
            for tr, base in zip(trs, recs):
                m = dict(base)
                m["age"] = round(now - tr.t, 1)
                m["arrive"] = self._arrival_s(tr, now)
                meta.append(m)
        return meta, P, S

    def feed(self, now):
        """The feed as one JSON document (the format feed.json has always had)."""
        head, P, S = self.feed_data(now)
        Pl, Sl = P.tolist(), S.tolist()
        for m, p, sg in zip(head["aircraft"], Pl, Sl):
            m["p"] = [[a, b, int(c)] for a, b, c in p]
            m["s"] = sg
        return head

    def write_feed(self, path, now):
        """feed.npz: the paths as arrays plus a small JSON header, read by feed_server.py without
        parsing millions of numbers. A .json path writes the old JSON feed instead."""
        if not path.endswith(".npz"):
            self._write(path, self.feed(now))
            return
        head, P, S = self.feed_data(now)
        m = head["aircraft"]
        col = lambda k, d=0: np.array([a.get(k) if a.get(k) is not None else d for a in m], float)
        cols = {"age": col("age"), "gs": col("gs"), "track": col("track"), "vr": col("vr"),
                "ground": np.array([bool(a["ground"]) for a in m], bool), "fc": np.array([bool(a["fc"]) for a in m], bool),
                "arrive": col("arrive", np.inf)}
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            np.savez(f, P=P, S=S, head=np.frombuffer(dumps(head), np.uint8), **cols)
        os.replace(tmp, path)

    def _arrival_s(self, tr, now):
        """Seconds after 'now' when the aircraft should have landed, or None.
        Lets the feed server drop flights that have landed."""
        end = tr.end
        if not self.has_faa_path(tr):
            return None                                    # no forecast, so no forecast arrival either
        if tr.land is None and tr.gs >= 50:
            end = min(end, tr.t + float(tr.route.cum[-1]) / tr.gs * 3600.0)
        return round(end - now, 1) if math.isfinite(end) else None

    # -- persistence
    def state(self):
        return {"version": STATE_VERSION,
                "layout": LAYOUT,
                "candidates": {c.name: {"last_t": c.last_t, "new_rate": c.new_rate, "expected": c.expected}
                               for c in self.cands},
                "error_model": self.err.to_json(),
                "rate": self.rate.to_json(), "budget": self.access[0].budget.to_json(),
                "other_budgets": {a.name: a.budget.to_json() for a in self.access[1:]},
                "traffic": self.traffic.to_json(), "radar": self.radar.to_json(),
                "query_log": [list(q) for q in self.query_log], "count_log": [list(c) for c in self.count_log]}

    def bootstrap(self, path):
        try:
            with open(path) as f:
                doc = json.load(f)
        except FileNotFoundError:
            return 0
        except (OSError, json.JSONDecodeError) as e:
            logging.warning("could not read %s (%s); starting fresh", path, e)
            return 0
        now = self.clock()
        gen = float(doc.get("generated", now)) + float(doc.get("lead_s", 0.0))
        n = 0
        for a in doc.get("aircraft", []):
            try:
                fx = a.get("fix")
                if fx:
                    tr = Track(fx.get("key") or a["hex"], float(fx["t"]), fx["lat"], fx["lon"], fx["alt"], fx["gs"],
                               fx["trk"], fx.get("turn", 0.0), fx.get("vr", 0.0), fx.get("accel", 0.0),
                               float("nan") if fx.get("sel_alt") is None else fx["sel_alt"],
                               bool(fx.get("on_ground", False)), a.get("flight") or "", src=fx.get("src", "adsb"),
                               claimed=fx.get("claimed") or "")
                    if a.get("id"):
                        self.uids[tr.hex] = a["id"]
                else:
                    tr = Track(a["hex"], gen, a["lat"], a["lon"], a.get("alt_ft", 0), a.get("gs_kt", 0),
                               a.get("track", 0), flight=a.get("flight") or "", on_ground=a.get("phase") == "ground")
            except (KeyError, TypeError, ValueError):
                continue
            if not tr.hex or now - tr.t > MAX_STALE_S or (tr.src == "swim" and (tr.alt > 60000 or abs(tr.vr) > MAX_VR_FPM)):
                continue
            if self.gate is not None and (self.gate.listed(tr.hex, a.get("reg"), tr.flight)
                                          or tr.src == "swim" and self.gate.faa_listed(tr.hex, tr.flight)):
                continue
            tr.vr = sane_vr(tr.vr)
            self._attach_route(tr)
            if now > tr.end + LANDED_GRACE_S:
                continue
            tr.phase = classify(tr)
            tr.last_query_t = tr.t
            self.tracks[tr.hex] = tr
            if tr.flight and not tr.hex.startswith("~"):
                self.call_hex[tr.flight] = (tr.hex, tr.t)
            n += 1
        st = doc.get("state") or {}
        saved = (st.get("candidates") or {}) if st.get("layout") == LAYOUT else {}   # circles moved: start fresh
        for c in self.cands:
            cs = saved.get(c.name)
            if cs:
                c.last_t, c.new_rate, c.expected = float(cs["last_t"]), float(cs["new_rate"]), float(cs["expected"])
        if st.get("error_model"):
            self.err.from_json(st["error_model"])
        if st.get("rate"):
            self.rate.from_json(st["rate"])
        if st.get("budget"):
            self.access[0].budget.from_json(st["budget"])
        for a in self.access[1:]:
            a.budget.from_json((st.get("other_budgets") or {}).get(a.name) or {})
        self.traffic.from_json(st.get("traffic") or {})
        self.radar.from_json(st.get("radar") or {})
        for name, log in (("query_log", self.query_log), ("count_log", self.count_log)):
            log.extend(tuple(x) for x in st.get(name) or [] if isinstance(x, list) and len(x) == 3 and now - x[0] <= STATUS_KEEP_S)
        self.radar_ages_t = -1e9
        logging.info("bootstrapped %d tracks from %s (file %.0f s old)", n, path, now - gen)
        return n

    # -- jitter
    def jitter(self, lat, lon):
        """Query point with Gaussian noise (std dev QUERY_JITTER_NM, clipped at 2.5 sigma).
        The scheduler keeps scoring the nominal circle; only the request is moved."""
        sd = self.query_jitter_nm
        if sd <= 0:
            return lat, lon
        dn = max(-2.5 * sd, min(2.5 * sd, random.gauss(0, sd)))
        de = max(-2.5 * sd, min(2.5 * sd, random.gauss(0, sd)))
        return lat + dn / 60.0, lon + de / (60.0 * max(math.cos(math.radians(lat)), 0.2))

    def radar_age(self, phase) -> float:
        """A radar fix counts as an ADS-B fix this many seconds older (learned; SWIM_PREFER_S until then)."""
        return self.radar_ages.get(phase, SWIM_PREFER_S)

    def refresh_radar_ages(self, now):
        if now - self.radar_ages_t >= 60:
            self.radar_ages = {p: self.radar.equivalent_age(p, self.err) for p in PHASES}
            self.radar_ages_t = now

    def position_age(self, tr: Track, now) -> float:
        """How old an aircraft's position is, counting a radar fix as an older ADS-B fix (radar_age)."""
        return min(now - tr.t + (self.radar_age(tr.phase) if tr.src == "swim" else 0.0), MAX_STALE_S)

    def age_sum_now(self, now) -> float:
        """Summed position age of the aircraft a box query would refresh: those in the last answer."""
        tracks, listed = self.tracks, self.adsb_only.tracks
        return sum(self.position_age(tr, now) for hx in self.box_seen if (tr := tracks.get(hx) or listed.get(hx)) is not None)

    def age_threshold(self, now) -> float:
        """Age-seconds to wait for before the next query, so that today's remaining quota lasts the day and
        the summed age is least. With n aircraft ageing, a gap of d seconds collects n d^2 / 2 age-seconds;
        the best gaps under a fixed number of queries all collect the same amount, so queries come in
        proportion to the square root of n."""
        end = self.budget.last_send(now)
        if self.budget.limit <= 0:
            left = (end - now) / BOX_MIN_S
        else:
            left = self.budget.left(now)
        if left <= 0:
            return math.inf
        # Counted from the last answer, where the current gap began (or from midnight, if that was yesterday).
        start = now if self.box_last is None else min(now, max(self.box_last, now // 86400 * 86400))
        return (self.traffic.sqrt_until(start, end) / left) ** 2 / 2

    def box_interval(self, now) -> float:
        """Expected seconds between box queries now, for logs: the gap whose age-seconds reach the threshold."""
        if self.box_every_s > 0:
            return max(MIN_GAP_S, self.box_every_s)
        th = self.age_threshold(now)
        if not math.isfinite(th):
            return (now // 86400 + 1) * 86400 - now
        return max(BOX_MIN_S, min(self._box_max(now), math.sqrt(2 * th / self.traffic.at(now))))

    def observed_max_s(self, now) -> float:
        """How long an aircraft without FAA route data is published after its last report. Polling the box, every
        aircraft is refreshed by each query, so it's OBSERVED_QUERY_SHARE of the time between queries: the expected
        gap, or the time since the last answer if the next query is late (so a slow or failed query doesn't blank
        them). An aircraft missing from the latest answer is dropped soon after. Never past MAX_STALE_S."""
        if not self.box_mode(now) or self.box_last is None:
            return OBSERVED_MAX_S
        gap = max(self.box_interval(now), now - self.box_last)
        return min(MAX_STALE_S, OBSERVED_QUERY_SHARE * gap)

    def _box_max(self, now) -> float:
        """BOX_MAX_S, unless today's queries can't cover the rest of the day at that spacing."""
        if self.budget.limit > 0 and self.budget.left(now) * BOX_MAX_S < self.budget.last_send(now) - now:
            return math.inf
        return BOX_MAX_S

    def box_due(self, now) -> bool:
        if self.box_last is None:
            return True
        since = now - self.box_last
        if self.box_every_s > 0:
            return since >= self.box_every_s
        if since < BOX_MIN_S:
            return False
        if since >= self._box_max(now):
            return True
        return self.age_area >= self.age_threshold(now)

    def must_send(self, now) -> bool:
        """Today's quota only gets used up if a query goes out now, even with nobody looking."""
        return not (self.box_mode(now) and self.box_every_s > 0) and self.budget.must_send(now)

    def next_deadline(self, now) -> float:
        """The moment a query that can't wait goes out, so the loop wakes for it exactly."""
        return max(self.budget.must_send_at(now), self.last_request + MIN_GAP_S)

    def _add_age(self, now):
        """Adds the age-seconds since the last check (trapezoids between checks)."""
        a = self.age_sum_now(now)
        self.age_area += (a + self.age_sum) / 2 * max(0.0, now - self.age_t)
        self.age_sum, self.age_t = a, now

    def box_mode(self, now) -> bool:
        return self.use_box and now >= self.box_off_until

    def next_wait(self):
        """Interval to the next query with Gaussian timing noise (never below half of it)."""
        now = self.clock()
        if self.box_mode(now):                 # check the age sum often enough to send the box query on time
            return BOX_CHECK_S
        if self.time_jitter <= 0:
            return self.rate.interval
        return self.rate.interval * max(0.5, 1.0 + random.gauss(0, self.time_jitter))

    def refresh_demand(self, now):
        if not self.demand_path:
            return
        d = read_demand(self.demand_path, now)
        if d is None:
            if not self._demand_warned:
                logging.warning("no %s yet (written by feed_server.py): no adsb.lol queries until someone "
                                "requests traffic", self.demand_path)
                self._demand_warned = True
            d = {}
        self.demand = d

    # -- main loop
    def step(self):
        now = self.clock()
        self.expire(now)
        self.adsb_only.expire(now)
        self.refresh_radar_ages(now)
        self._strip_listed()
        self.merge_swim(now)
        self._italia_step(now)
        self.select_access(now)
        if now < self.rate.pause_until:
            return
        if self.box_mode(now):
            self._box_step(now)
            return
        must = self.must_send(now)
        if not self.can_request(now) or self.budget.hold(now) or not (must or self.budget.available(now)):
            return
        self.refresh_demand(now)
        cand = self.choose_query(now)
        if cand is None and must:
            cand = self.choose_query(now, anywhere=True)
        if cand is None:
            return
        cand.last_attempt = now
        self._count_request()
        qlat, qlon = self.jitter(cand.lat, cand.lon)
        ok = False
        try:
            data = self.fetch(qlat, qlon)
            n, new = self.ingest(cand, data, now)
            ok = True
            self.rate.ok(now)
            logging.debug("query %-4s: %4d ac, %3d new | tracking %5d", cand.name, n, new, len(self.tracks))
        except urllib.error.HTTPError as e:
            self._http_error(e, now, cand.name)
        except Exception as e:
            logging.warning("query %s failed: %s", cand.name, e)
        self.query_log.append((now, "circle", ok))

    def _italia_step(self, now):
        """Takes in ADSBItalia's last answer, and asks about the next circle being viewed when it's time."""
        src = self.italia
        if src is None:
            return
        got = src.take()
        if got is not None:
            name, data = got
            try:                                           # a Candidate of its own: the circles' timing is adsb.lol's
                n, new = self.ingest(Candidate(name, *CIRCLES[name]), data, now)
                self.italia_new += new
                for a in data["ac"]:                       # listed aircraft aren't in self.tracks, so never counted
                    tr = self.tracks.get(a["hex"])
                    if tr is not None and tr.src == "adsb" and adsbitalia.usable(a) and abs(data["now"] / 1000 - a["seen_pos"] - tr.t) < 0.01:
                        self.italia_fix[a["hex"]] = tr.t
                logging.debug("ADSBItalia %-4s: %4d ac, %3d new", name, n, new)
            except Exception:
                logging.exception("ADSBItalia: answer not used")
        if src.due(now):
            self.refresh_demand(now)
            src.start({k: c for k, c in CIRCLES.items() if not self.demand_path or k in self.demand}, now)

    def italia_added(self, now):
        """Aircraft in the area whose newest fix, at most ITALIA_ADDED_S old, is ADSBItalia's and that weren't in
        adsb.lol's last answer. None when there is no whole-country answer to compare with."""
        for hx, t in list(self.italia_fix.items()):
            tr = self.tracks.get(hx)
            if tr is None or tr.t != t or now - t > ITALIA_ADDED_S:
                del self.italia_fix[hx]
        if not self.box_mode(now) or self.box_last is None:
            return None
        s, n, w, e = BOX
        return sum(1 for hx in self.italia_fix if hx not in self.box_seen
                   and s <= self.tracks[hx].lat <= n and w <= self.tracks[hx].lon <= e)

    def credit(self) -> str:
        """Where the ADS-B positions come from, for everything published."""
        return "Contains data from adsb.lol (ODbL)" + (f" and {adsbitalia.CREDIT}" if self.italia is not None else "")

    def _box_step(self, now):
        """One query for the whole area, when it is due."""
        # Not budget.available(): its burst limit would flatten the busy hours to the day's average.
        if self.budget.limit > 0 and self.budget.left(now) <= 0:
            return
        if self.box_last is not None:
            self._add_age(now)
        if not self.can_request(now):
            return
        must = self.must_send(now)
        if not must:
            if self.box_every_s <= 0 and self.budget.hold(now):
                return
            if now < self.box_next or not self.box_due(now):
                return
        self.refresh_demand(now)
        if self.demand_path and not self.demand and not must:   # nobody is looking, and no query would go to waste
            return
        self._count_request()
        self.box_next = now + self.box_interval(now)   # a failed query is retried after a normal gap, not at once
        ok = False
        try:
            data = self.fetch_box()
            if not isinstance(data, dict) or not isinstance(data.get("ac"), list):
                raise ValueError("no aircraft list in the answer")
            n, new = self.ingest(self.box_cand, data, now)
            self._box_circles([a for a in data["ac"] if a.get("hex") not in self.adsb_only.tracks], now)
            if self.gate is not None:
                self.gate.note_adsb(sum(1 for a in data["ac"] if a.get("hex") in self.adsb_only.tracks), now)
            if self.box_last is not None and BOX_MIN_S <= now - self.box_last <= BOX_MAX_S:
                gap = now - self.box_last          # the age sum grew by about n_eff a second over the gap
                self.traffic.learn(now - gap / 2, 2 * self.age_area / gap ** 2)
            self.box_seen = {a["hex"] for a in data["ac"] if a.get("hex") and a.get("lat") is not None}
            self.box_last, self.age_t, self.age_area = now, now, 0.0
            self.age_sum = self.age_sum_now(now)
            self.box_next = 0.0
            ok = True
            self.rate.ok(now)
            logging.debug("query US  : %4d ac, %3d new | tracking %5d", n, new, len(self.tracks))
        except urllib.error.HTTPError as e:
            if e.code in BOX_GONE_CODES:
                self._box_gone(now, f"HTTP {e.code}")
            else:
                self._http_error(e, now, "US")
        except ValueError as e:                    # includes an answer that isn't JSON
            self._box_gone(now, str(e))
        except Exception as e:
            logging.warning("box query failed: %s", e)
        self.query_log.append((now, "box", ok))

    # -- status page
    def note_counts(self, now):
        """Keeps the aircraft count every COUNT_EVERY_S, and forgets counts and queries over a day old."""
        if not self.count_log or now - self.count_log[-1][0] >= COUNT_EVERY_S:
            radar = sum(1 for tr in self.tracks.values() if tr.src == "swim")
            self.count_log.append((now, len(self.tracks) + len(self.adsb_only.tracks) - radar, radar))
        for log in (self.count_log, self.query_log):
            while log and now - log[0][0] > STATUS_KEEP_S:
                log.popleft()

    def status_doc(self, now):
        """What status.json holds: everything here is about the system, nothing about any user."""
        hour0 = (now // 3600 - 23) * 3600
        per_hour = [[hour0 + 3600 * i, 0, 0] for i in range(24)]
        for t, _, ok in self.query_log:
            i = int((t - hour0) // 3600)
            if 0 <= i < 24:
                per_hour[i][1 if ok else 2] += 1
        day = [q for q in self.query_log if now - q[0] <= STATUS_KEEP_S]
        radar = sum(1 for tr in self.tracks.values() if tr.src == "swim")
        tracked = len(self.tracks) + len(self.adsb_only.tracks)
        box = self.box_mode(now)
        err = {}
        for p in PHASES:
            row = {}
            for mins in (1, 5, 10, 15):
                i = min(int(mins * 60 // self.err.BIN_S), self.err.NBINS - 1)
                n = int(self.err.n[p][i])
                row[str(mins)] = [round(math.sqrt(self.err.mse[p][i]), 3), n] if n >= self.err.MIN_SAMPLES else [None, n]
            err[p] = row
        return {
            "generated": now,
            "aircraft": {"tracked": tracked, "adsb": tracked - radar, "radar": radar},
            "history": [[round(t), a, r] for t, a, r in self.count_log],
            "queries": {
                "day": len(day), "failed": sum(1 for q in day if not q[2]),
                "box": sum(1 for q in day if q[1] == "box"), "circle": sum(1 for q in day if q[1] == "circle"),
                "per_hour": per_hour,
                "today": self.budget.used, "limit": self.budget.limit,
                "mode": "box" if box else "circles",
                "every_s": round(self.box_interval(now)) if box else round(self.rate.interval, 1),
                "position_age_s": round(self.age_sum / len(self.box_seen), 1) if box and self.box_seen else None,
                "watched": bool(self.demand) or not self.demand_path or self.must_send(now),
            },
            **({"adsbitalia": {**self.italia.status(now), "added": self.italia_added(now)}} if self.italia is not None else {}),
            "error_model": err,
            "error_dropped": self.err.dropped,
            "ab": {k: {"route_nm": round(math.sqrt(r), 3), "dr_nm": round(math.sqrt(d), 3), "n": n,
                       "route_on": self.err.route_better(k)} for k, (r, d, n) in self.err.ab.items()},
            "radar": {p: {"rms_nm": round(math.sqrt(self.radar.mse[p]), 3), "n": self.radar.n[p],
                          "equivalent_age_s": round(self.radar_age(p), 1)} for p in PHASES},
        }

    def _box_gone(self, now, why):
        self.box_off_until = now + BOX_RETRY_S
        logging.warning("adsb.lol box query not accepted (%s): polling circles for %.0f min", why, BOX_RETRY_S / 60)

    def _box_circles(self, ac, now):
        """Each circle has just been seen in full: so the circle scheduler, if it takes over, starts from here."""
        pts = np.array([(a["lat"], a["lon"]) for a in ac if a.get("lat") is not None and a.get("lon") is not None])
        for c in self.cands:
            k = int((haversine_nm(pts[:, 0], pts[:, 1], c.lat, c.lon) <= RADIUS_NM).sum()) if len(pts) else 0
            c.expected = k if c.expected < 0 else c.expected + 0.5 * (k - c.expected)
            c.last_t = now

    def _http_error(self, e, now, what):
        if e.code == 429:
            ra = e.headers.get("Retry-After") if e.headers else None
            try:
                ra = float(ra) if ra else None
            except ValueError:
                ra = None
            self.rate.throttled(now, ra)
            logging.warning("429 from adsb.lol -> %s", self.rate.status(now))
        elif e.code == 401:                            # key rejected: use the next one for a while
            self.api.rejected_until = now + KEY_RETRY_S
            logging.warning("adsb.lol rejected %s, trying it again in %.0f min", self.api.name, KEY_RETRY_S / 60)
            if self.api is self.access[-1]:            # nothing left to fall back to
                self.rate.pause_until = now + KEY_RETRY_S
        elif e.code >= 500:
            self.rate.server_error(now)
            logging.warning("HTTP %s from adsb.lol, pausing 30 s", e.code)
        else:
            logging.warning("HTTP %s from adsb.lol for %s", e.code, what)

    def _write(self, path, doc):
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(json.dumps(doc, separators=(",", ":")).encode())
        os.replace(tmp, path)

    def run(self, out_path="positions.json", lead_s=0.0, bootstrap=True, info_path="aircraft_info.json",
            public_path="public_positions.json", feed_path="feed.npz", status_path="status.json"):
        self.db = self.adsb_only.db = AircraftDB()
        self.db.housekeeping(self.clock())
        if bootstrap:
            self.info.load(info_path)
            self.info.trim(self.clock())
            if self.gate is not None:                      # adsb.lol's LADD flags, and those aircraft's call signs
                for hx, rec in list(self.info.db.items()):
                    fresh = self.clock() - rec.get("last_seen", 0) <= CALL_HEX_MAX_AGE_S
                    if self.gate.saw_adsb({"hex": hx, "r": rec.get("r"), "dbFlags": rec.get("dbFlags"),
                                           "flight": rec.get("flight") if fresh else ""}, rec.get("last_seen", 0)):
                        del self.info.db[hx]               # adsb_only has its own details, in memory only
            for hx, rec in self.info.db.items():           # who flew which callsign in the last few hours
                cs, seen = rec.get("flight"), rec.get("last_seen", 0)
                if cs and self.clock() - seen <= CALL_HEX_MAX_AGE_S and seen > self.call_hex.get(cs, (None, 0))[1]:
                    self.call_hex[cs] = (hx, seen)
            self.bootstrap(out_path)
        self.load_request_log(REQUEST_LOG)                 # even with --fresh: the 20 s and the quota still hold
        import signal
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
        try:
            self._loop(out_path, lead_s, info_path, public_path, feed_path, status_path)
        except KeyboardInterrupt:
            logging.info("shutting down")
        finally:
            self.info.save(info_path)
            if self.swim is not None:
                self.swim.stop()
            if self.gate is not None:
                self.gate.close()

    def _loop(self, out_path, lead_s, info_path, public_path, feed_path="feed.npz", status_path="status.json"):
        next_t = self.clock()
        last_info_save = last_log = self.clock()
        last_feed = last_state = last_status = last_layers = last_layers_error = 0.0
        while True:
            self.step()
            now = self.clock()
            if now - last_state >= STATE_SAVE_EVERY_S:
                snap = self.snapshot(now, lead_s)
                self._write(out_path, {"generated": now, "lead_s": lead_s, "aircraft": snap, "state": self.state()})
                self._write(public_path, self.public_doc(now, lead_s, snap))
                last_state = now
            self.note_counts(now)
            if status_path and now - last_status >= STATUS_EVERY_S:
                self._write(status_path, self.status_doc(now)); last_status = now
            if feed_path and now - last_feed >= FEED_EVERY_S:
                self.write_feed(feed_path, now); last_feed = now
            if self.layers_path and now - last_layers >= LAYERS_EVERY_S:
                last_layers = now
                try:
                    self.layers.write(self.layers_path, now)
                except Exception:                          # it's new: a fault in it mustn't stop the main feed
                    if now - last_layers_error >= 600:
                        last_layers_error = now
                        logging.exception("MSCLO Traffic feed failed")
            if now - last_info_save >= INFO_SAVE_EVERY_S:
                self.info.trim(now)
                self.adsb_only.info.trim(now)
                self.info.save(info_path); last_info_save = now
            self.db.housekeeping(now)
            if self.swim is not None:
                self.swim.housekeeping(now)
            if self.gate is not None:
                self.gate.housekeeping(now, self.listed_with_faa_data)
            if now - last_log >= 600:
                last_log = now
                mode = f"whole country, now about every {self.box_interval(now):.0f} s, age sum {self.age_sum:.0f} s" if self.box_mode(now) else self.rate.status(now)
                logging.info("tracking %d | %s | %s | viewed: %s", len(self.tracks), mode,
                             self.budget.status(now), ", ".join(sorted(self.demand)) or "nothing")
                if self.italia is not None:
                    st = self.italia.status(now)
                    logging.info("ADSBItalia: %d requests in 24 h, %d failed | %d aircraft added since the last line",
                                 st["day"], st["failed"], self.italia_new)
                    self.italia_new = 0
                logging.info("error model: %s", self.err.summary())
                logging.info(self.radar.summary(self.err))
                if self.swim is not None:
                    logging.info(self.swim.status())
                if self.gate is not None:
                    logging.info("LADD: %d aircraft dropped from the FAA data in the last %.0f h | FAA data %s: %s",
                                 self.gate.dropped_24h(now), self.gate.planes.hours(now), "on" if self.gate.open else "OFF", self.gate.why)
            next_t = max(next_t + self.next_wait(), now)       # never burst to catch up
            if now < (d := self.next_deadline(now)) < next_t:
                next_t = d
            time.sleep(max(0.0, next_t - self.clock()))


class AdsbOnly(Forecaster):
    """Aircraft on the FAA's LADD list, tracked from ADS-B alone, so that where they are and everything else known about
    them never touched FAA data.

    What comes in is their records from adsb.lol's answers, and the community aircraft database (type and registration).
    There is no way in for SWIM data: no flight plans, routes, radar positions, assigned altitudes, or figures learned
    from them, and not even the FAA's public runway data. It has its own tracks, aircraft details and error model, all in
    memory only. The Forecaster beside it, which has the FAA data, hands it the records and reads its part of the feed;
    the only FAA information that decides anything here is the LADD list itself.

    Without a route these aircraft can't be given a published forecast, like any aircraft without FAA data: they
    would be shown where they were last seen, for up to the Forecaster's observed_max_s()."""

    def __init__(self, clock=time.time):
        super().__init__(fetch=self._no_fetch, fetch_box=self._no_fetch, clock=clock, runways=Runways(None))

    @property
    def swim(self):
        return None

    @swim.setter
    def swim(self, value):
        if value is not None:
            raise ValueError("no FAA data may be given to AdsbOnly")

    @staticmethod
    def _no_fetch(*_):
        raise RuntimeError("AdsbOnly gets its data from the Forecaster's queries")

    def blocked(self, rec) -> bool:
        """Listed aircraft are all there are here; whether any are published is up to Forecaster.show_listed."""
        return False

    def public_call(self, flight, reg):
        """Always left out, even an airline-style one."""
        return None


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="positions.json", help="internal state + estimates (used to resume)")
    ap.add_argument("--public", default="public_positions.json", help="LADD-filtered output for public use")
    ap.add_argument("--feed", default="feed.npz", help="traffic feed read by feed_server.py (.npz; a .json name writes the old JSON feed)")
    ap.add_argument("--layers", default="layers.npz", help="MSCLO Traffic feed read by feed_server.py (see layers.py); empty string = none")
    ap.add_argument("--status", default="status.json",
                    help="status for feed_server.py's /status page, written every minute; empty string = none")
    ap.add_argument("--salt", default="id_salt.json", help="where the secret salt of the public ids is kept across restarts; empty string = memory only")
    ap.add_argument("--info", default="aircraft_info.json", help="per-aircraft details file (keyed by hex)")
    ap.add_argument("--lead", type=float, default=0.0, help="report positions this many seconds ahead")
    ap.add_argument("--min-interval", type=float, default=MIN_INTERVAL_S,
                    help="fastest allowed interval between circle queries in seconds, at least 20 (default %(default)s)")
    ap.add_argument("--jitter-nm", type=float, default=QUERY_JITTER_NM,
                    help="std dev (NM) of random noise added to each query point, 0 = off (default %(default)s)")
    ap.add_argument("--time-jitter", type=float, default=TIME_JITTER,
                    help="std dev of random noise on the wait between queries, as a fraction of it (default %(default)s)")
    ap.add_argument("--daily-budget", type=int, default=DAILY_BUDGET,
                    help="adsb.lol queries allowed per UTC day, 0 = no limit (default %(default)s)")
    ap.add_argument("--demand", default=DEMAND_PATH,
                    help="demand file written by feed_server.py; only circles requested in the last 15 min are "
                         "polled. Pass an empty string to poll everywhere (default %(default)s)")
    ap.add_argument("--no-box", action="store_true",
                    help="poll 250 NM circles only, never the whole area in one request")
    ap.add_argument("--box-every", type=float, default=0.0,
                    help="fixed seconds between whole-country queries; 0 = time them to keep the sum of position "
                         "ages lowest within the daily budget (default %(default)s)")
    ap.add_argument("--no-swim", action="store_true", help="don't connect to FAA SWIM even if configured")
    ap.add_argument("--fresh", action="store_true", help="ignore saved positions / aircraft info at startup")
    ap.add_argument("-q", "--quiet", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true", help="log every query")
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING if args.quiet else logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    swim = None
    gate = LaddGate(swim_mod.load_config()["ladd_file"]) if swim_mod is not None else LaddGate()
    if not args.no_swim and swim_mod is not None:
        swim = swim_mod.SwimFusion(gate=gate)
        try:
            swim.start()
        except Exception as e:
            logging.error("SWIM connection failed (%s); continuing with ADS-B only", e)
    elif swim_mod is None:
        logging.warning("swim_ingest.py not found: SWIM features disabled")
    fc = Forecaster(swim=swim, min_interval=args.min_interval, gate=gate, italia=adsbitalia.from_env())
    fc.layers_path = args.layers
    fc.set_anon(anon.Anonymizer(args.salt or None))
    fc.query_jitter_nm, fc.time_jitter = max(0.0, args.jitter_nm), max(0.0, args.time_jitter)
    fc.budget.limit, fc.demand_path = max(0, args.daily_budget), args.demand
    fc.use_box, fc.box_every_s = not args.no_box, max(0.0, args.box_every)
    if fc.show_listed:
        logging.warning("SHOW_LISTED_AIRCRAFT is on: aircraft on the LADD list are published, from ADS-B alone")
    fc.run(
        args.out, args.lead, bootstrap=not args.fresh, info_path=args.info, public_path=args.public,
        feed_path=args.feed, status_path=args.status)
