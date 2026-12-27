"""
ADSBItalia (https://adsbitalia.it), a second source of ADS-B positions beside adsb.lol. Off unless ADSBITALIA=1.

It answers one circle of up to 250 NM per request, so the forecaster asks it about the circles of circles.py that people
are looking at, in turn. Its answers go in the same way as adsb.lol's, so they pass the same LADD split, and they count as
ADS-B, never as FAA data. Nothing depends on it: requests are made on a thread of their own, and when they fail or are
refused it waits and the forecaster carries on with adsb.lol alone, whose own timing and quota are untouched.

Settings, from the environment (never commit the key):
  ADSBITALIA=1             use it
  ADSBITALIA_API_KEY       the key
  ADSBITALIA_INTERVAL_S    seconds between requests, 10 if not set, at least 1

The fields of its answers aren't documented, so parse() takes the common readsb layout (as adsb.lol's) and refuses
anything else. tools/check_adsbitalia.py shows what it really sends, and how much of the US it covers.

Data: CC BY-NC-SA 4.0, credited as "ADSBItalia (adsbitalia.it)".
"""
from __future__ import annotations
import gzip, json, logging, math, os, threading, time, urllib.error, urllib.request
from collections import deque

URL = "https://adsbitalia.it/data-api/v1/point/{lat:.4f}/{lon:.4f}/{r}"
RADIUS_NM = 250
TIMEOUT_S = 20.0
DEFAULT_INTERVAL_S, MIN_INTERVAL_S = 10.0, 1.0
RETRY_S, RETRY_MAX_S = 60.0, 900.0     # wait after a failure, doubling up to this while they go on
REFUSED_S = 3600.0                     # ... and after the key is refused
MAX_SKEW_S = 60.0                      # an answer made longer ago than this isn't used
USER_AGENT = "adsb-forecaster/1.1 (personal, non-commercial)"
CREDIT = "ADSBItalia (adsbitalia.it, CC BY-NC-SA 4.0)"
LADD_FLAG = 8

NUMBERS = ("lat", "lon", "seen_pos", "gs", "track", "true_heading", "track_rate", "alt_geom", "baro_rate", "geom_rate",
           "nav_altitude_fms", "nav_altitude_mcp")
TEXTS = ("flight", "r", "t", "desc", "squawk", "category", "emergency")


def _number(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _aircraft(a):
    """One aircraft with only the fields the forecaster uses, each of the right kind, or None without an address."""
    if not isinstance(a, dict) or not isinstance(a.get("hex"), str) or not a["hex"].strip():
        return None
    out = {"hex": a["hex"].strip().lower()}
    for k in NUMBERS:
        if (v := _number(a.get(k))) is not None:
            out[k] = v
    alt = "ground" if a.get("alt_baro") == "ground" else _number(a.get("alt_baro"))
    if alt is not None:
        out["alt_baro"] = alt
    for k in TEXTS:
        if isinstance(a.get(k), str) and a[k].strip():
            out[k] = a[k].strip()
    # Only a LADD flag is taken: anything else here would replace the flags adsb.lol gave, a LADD flag among them.
    if int(_number(a.get("dbFlags")) or 0) & LADD_FLAG:
        out["dbFlags"] = LADD_FLAG
    if not (-90 <= out.get("lat", 0) <= 90 and -180 <= out.get("lon", 0) <= 180 and out.get("seen_pos", 0) >= 0):
        for k in ("lat", "lon", "seen_pos"):
            out.pop(k, None)
    return out


def usable(a) -> bool:
    return all(k in a for k in ("lat", "lon", "seen_pos"))


def parse(doc, received):
    """An answer as {"now": ms, "ac": [...]}, like adsb.lol's. ValueError if it isn't laid out as expected or is old."""
    ac = next((doc[k] for k in ("ac", "aircraft") if isinstance(doc.get(k), list)), None) if isinstance(doc, dict) else None
    if ac is None:
        raise ValueError("no aircraft list in the answer")
    out = [r for r in map(_aircraft, ac) if r]
    if ac and not any(map(usable, out)):
        raise ValueError("no aircraft in the answer has hex, lat, lon and seen_pos")
    now = _number(doc.get("now"))
    if now is None:
        now = received
    elif now > 1e11:
        now /= 1000.0
    if received - now > MAX_SKEW_S:
        raise ValueError(f"the answer is {received - now:.0f} s old")
    return {"now": min(now, received) * 1000.0, "ac": out}     # never in the future, where nothing newer could replace it


def fetch(key, lat, lon, radius=RADIUS_NM):
    """The answer as sent, decoded from JSON."""
    req = urllib.request.Request(URL.format(lat=lat, lon=lon, r=radius), headers={
        "User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "gzip", "X-API-Key": key})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        body = r.read()
        if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
            body = gzip.decompress(body)
    return json.loads(body)


def from_env(clock=time.time):
    """The source if it's switched on and has a key, or None."""
    if os.environ.get("ADSBITALIA", "").lower() not in ("1", "true", "yes"):
        return None
    key = (os.environ.get("ADSBITALIA_API_KEY") or "").strip()
    if not key:
        logging.warning("ADSBITALIA is on but ADSBITALIA_API_KEY isn't set: not using it")
        return None
    if not key.isascii() or not key.isprintable() or " " in key:    # http.client would put it in the error, and so in the log
        logging.warning("ADSBITALIA_API_KEY has characters a key can't have: not using ADSBItalia")
        return None
    every = _number(os.environ.get("ADSBITALIA_INTERVAL_S") or DEFAULT_INTERVAL_S)
    if every is None:
        logging.warning("ADSBITALIA_INTERVAL_S isn't a number: using %.0f s", DEFAULT_INTERVAL_S)
        every = DEFAULT_INTERVAL_S
    return Source(lambda lat, lon: fetch(key, lat, lon), every, clock)


def _in_background(job):
    threading.Thread(target=job, name="adsbitalia", daemon=True).start()


class Source:
    """Asks about one circle at a time. The main loop calls due() and start(), and collects the answer with take()."""

    def __init__(self, get, interval_s=DEFAULT_INTERVAL_S, clock=time.time, run=_in_background):
        self.get, self.interval, self.clock, self.run = get, max(MIN_INTERVAL_S, interval_s), clock, run
        self.next_t = clock() + self.interval          # so restarts can't come closer together than the interval
        self.asked = {}                                # circle -> when it was last asked about
        self.busy = False
        self.answer = None                             # (circle, parsed answer), waiting for take()
        self.failures = 0                              # in a row
        self.log = deque()                             # (time, answered) for the last 24 hours

    def due(self, now) -> bool:
        if self.next_t - now > max(self.interval, REFUSED_S):      # the clock was set back
            self.next_t = now + self.interval
        return not self.busy and self.answer is None and now >= self.next_t

    def start(self, circles, now):
        """Ask about the one of these circles (name -> (lat, lon)) that has waited longest."""
        if not circles:
            return
        name = min(circles, key=lambda k: self.asked.get(k, -math.inf))
        self.asked[name], self.busy, self.next_t = now, True, now + self.interval
        self.run(lambda: self._ask(name, *circles[name]))

    def _ask(self, name, lat, lon):
        ok = False
        try:
            self.answer = name, parse(self.get(lat, lon), self.clock())
            self.failures, ok = 0, True
        except Exception as e:                         # whatever it is, only this source stops for a while
            self.failures += 1
            wait = min(RETRY_MAX_S, RETRY_S * 2 ** min(self.failures - 1, 10))
            if isinstance(e, urllib.error.HTTPError):
                if e.code in (401, 403):
                    wait = REFUSED_S
                elif e.code == 429:
                    asked = _number(e.headers.get("Retry-After") if e.headers else None) or 0.0
                    wait = min(REFUSED_S, max(wait, asked))
            self.next_t = self.clock() + max(wait, self.interval)
            logging.warning("ADSBItalia: %s, trying again in %.0f s", e, max(wait, self.interval))
        self.log.append((self.clock(), ok))
        self.busy = False

    def take(self):
        """The (circle, answer) that has come in, once, or None."""
        a, self.answer = self.answer, None
        return a

    def status(self, now) -> dict:
        while self.log and now - self.log[0][0] > 86400:
            self.log.popleft()
        log = list(self.log)
        return {"day": len(log), "failed": sum(1 for _, ok in log if not ok), "every_s": self.interval,
                "working": self.failures == 0}
