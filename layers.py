"""MSCLO Traffic: how to work out where every aircraft is, instead of where it is.

Like the elements of an orbit, each aircraft is sent as its last real fix, its speed, and the line it is moving along. The phone
does the rest, for any moment, with no more help from the server (https://msclo.arkturis.com/apidocs#msclo-traffic; clients/msclo-traffic.js is the reference code).

FAA data and ADS-B are kept apart until the last step, because of the FAA's LADD rules:

  FaaLayer    flights from SWIM alone: the newest radar fix, and the flight plan route ahead of it.
  AdsbLayer   aircraft from adsb.lol alone: the newest ADS-B fix. No FAA data goes into its records.
  Links       which ADS-B aircraft is flying which flight plan, and so which route it is moved along. This is the only place
              the two meet, and it is sent as a table of its own: neither layer's records are changed by it.

Aircraft on the LADD list never get anything from the FAA. Their FAA data is dropped as it arrives (ladd.py), before any of this,
and their ADS-B records go to AdsbOnly, which has no FAA data. Both layers are checked against the list again as they are written.
Listed aircraft are left out altogether unless SHOW_LISTED_AIRCRAFT is on. Then they are added from AdsbOnly as the feed is written,
after the matching, so they are only ever a straight line.

An aircraft without a route, or not yet confirmed on it, is moved in a straight line at its last ground speed.
"""
from __future__ import annotations
import hashlib, json, math, os
import numpy as np
import anon

CONFIRM = 3                  # fixes in a row that must agree with a flight plan before an aircraft is put on its route
RELEASE = 3                  # fixes in a row that disagree before the match is given up
PAIR_S = 60.0                # a radar fix and an ADS-B fix this close in time can be compared
PAIR_NM = 3.0                # ... and this close together are the same aircraft (as in RadarModel)
APART_NM = 10.0              # ... and this far apart are not
PAIR_TRK = 30.0              # degrees between their tracks
NEAR_NM, NEAR_FT, NEAR_TRK, NEAR_KT = 1.5, 500.0, 20.0, 40.0    # matching by position alone is stricter
HIST_S = 150.0               # radar fixes kept this long, for the vertical rate


def route_id(geo):
    """Short name made from the route's points: the same points always get the same name, so a route can be kept for good."""
    if geo.rid is None:
        q = np.rint(np.stack([geo.lat, geo.lon], 1) * 1e4).astype("<i4")
        geo.rid = hashlib.blake2b(q.tobytes(), digest_size=6).hexdigest()
    return geo.rid


def route_points(geo):
    return [[round(a, 4), round(b, 4)] for a, b in zip(geo.lat.tolist(), geo.lon.tolist())]


def fix_list(tr):
    """[time, lat, lon, altitude, ground speed, track, acceleration, vertical rate, level-off altitude, on the ground]"""
    return [round(tr.t, 1), round(tr.lat, 5), round(tr.lon, 5), round(tr.alt), round(tr.gs, 1), round(tr.trk, 1),
            round(tr.accel, 3), 0 if tr.on_ground else round(tr.vr), None if math.isnan(tr.sel_alt) else round(tr.sel_alt),
            1 if tr.on_ground else 0]


def faa_id(fc, cs):
    """The id of a flight in the FAA's layer. It says nothing about which aircraft it is: the links do."""
    return fc.anon.id("FAA " + cs)


def clean(d):
    return {k: v for k, v in d.items() if v is not None and v != ""}


def course(af, tr):
    """How to move a fix along its route: the route, the next point on it, and the forecast landing."""
    p = tr.route
    end = tr.end
    if tr.land is None and tr.gs >= 50:
        end = min(end, tr.t + float(p.cum[-1]) / tr.gs * 3600.0)
    return {"route": route_id(p.geo), "next": p.nxt, "end": round(end, 1) if math.isfinite(end) else None,
            "land": [round(tr.land[0], 5), round(tr.land[1], 5), round(tr.land[2])] if tr.land else None}


class Row:
    """One published record: its JSON, and what the server needs to tell whether it can be in an area."""
    __slots__ = ("id", "js", "t", "lat", "lon", "gs", "geo")

    def __init__(self, doc, tr, geo=None):
        self.id = doc["id"]
        self.js = json.dumps(doc, separators=(",", ":"))
        self.t, self.lat, self.lon, self.gs, self.geo = tr.t, tr.lat, tr.lon, 0.0 if tr.on_ground else tr.gs, geo


class FaaLayer:
    """Flights as SWIM alone tells them."""

    def __init__(self, fc, af):
        self.fc, self.af = fc, af
        self.fixes = {}              # callsign -> Track (radar only)
        self.rows = {}               # callsign -> (list version, Row, or None if it may not be shown)
        self.new = []                # callsigns with a new fix since the last update

    def update(self, now):
        af, fc = self.af, self.fc
        flights = {fp.callsign: fp for fp in fc.swim.store.recent_positions(now, af.MAX_STALE_S)} if fc.swim is not None else {}
        for cs in [c for c in self.fixes if c not in flights]:
            del self.fixes[cs]
            self.rows.pop(cs, None)
        self.new, batch = [], []
        for cs, fp in flights.items():
            old = self.fixes.get(cs)
            if old is not None and fp.pos_t <= old.t:
                continue
            if old is not None and not af.same_plane(old, fp.pos_t, fp.pos_lat, fp.pos_lon):
                old = None                                 # the callsign is on another aircraft now
            trk, gs = fp.pos_trk, fp.pos_gs
            if old is not None:
                if trk is None:
                    trk = af.bearing(old.lat, old.lon, fp.pos_lat, fp.pos_lon) if fp.pos_t - old.t > 5 else old.trk
                gs = old.gs if gs is None else gs
            if trk is None or gs is None:
                continue
            tr = af.Track("~" + cs, fp.pos_t, fp.pos_lat, fp.pos_lon, fp.pos_alt if fp.pos_alt is not None else old.alt if old else 0.0,
                          gs, trk, vr=fc._swim_vr(old, fp), sel_alt=float(fp.assigned_alt) if fp.assigned_alt else math.nan,
                          flight=cs, src="swim")
            hist = [h for h in (old.hist if old else []) if tr.t - h.t <= HIST_S]
            tr.hist = hist + [af.replace(tr, hist=None)]
            batch.append((tr, fp))
        if not batch:
            return
        paths = fc.swim.paths_for_plans([(fp, tr.lat, tr.lon, tr.trk, False) for tr, fp in batch])
        for (tr, fp), p in zip(batch, paths):
            tr.route = p
            tr.dep, tr.arr = fc.swim.store.airports(fp, now, p is not None)
            af.forecast_landing(tr, fc.runways, tr.dep, tr.arr)
            tr.phase = af.classify(tr)
            self.fixes[tr.flight] = tr
            self.rows.pop(tr.flight, None)
            self.new.append(tr.flight)

    def _row(self, cs, tr, fp):
        """The FAA's own record of the flight. No ICAO address: the plan's can have come from ADS-B."""
        fc, af = self.fc, self.af
        rec = None
        if fc.db is not None:
            rec = fc.db.by_reg(cs) if af.N_NUMBER.fullmatch(cs) else fc.db.by_hex(fp.hex) if fp.hex else None
        rec = rec or {}
        if fc.blocked({"hex": fp.hex, "reg": rec.get("r"), "flight": cs, "known": bool(rec),
                       "flags": af.AircraftInfo.flag_names(rec.get("dbFlags"))}):
            return None
        doc = {"id": faa_id(fc, cs), "flight": anon.public_call(cs, rec.get("r")), "t": fp.actype, "dep": tr.dep, "arr": tr.arr, "phase": tr.phase, "fix": fix_list(tr)}
        if tr.route is not None:
            doc.update(course(af, tr))
        return Row(clean(doc), tr, tr.route.geo if tr.route is not None else None)

    def published(self, now, line_max):
        listing = (self.fc.gate.version if self.fc.gate is not None else None, self.fc.anon.version)
        for cs, tr in self.fixes.items():
            if now - tr.t > (self.af.MAX_STALE_S if tr.route is not None else line_max) or now > tr.end + self.af.LANDED_GRACE_S:
                continue
            c = self.rows.get(cs)
            if c is None or c[0] != listing:
                fp = self.fc.swim.store.by_call.get(cs)
                if fp is None:
                    continue
                c = self.rows[cs] = (listing, self._row(cs, tr, fp))
            if c[1] is not None:
                yield cs, c[1]


class AdsbLayer:
    """Aircraft as adsb.lol alone tells them."""

    def __init__(self, fc, af):
        self.fc, self.af = fc, af
        self.fixes = {}              # ICAO address -> Track (ADS-B only, never given a route)
        self.rows = {}
        self.ids = {}                # as first given, for as long as the aircraft is tracked
        self.new = []

    def add(self, ac, t_now):
        """The unlisted aircraft in an adsb.lol answer."""
        af = self.af
        for a in ac:
            hx, lat, lon, seen = a.get("hex"), a.get("lat"), a.get("lon"), a.get("seen_pos")
            if not hx or lat is None or lon is None or seen is None or seen > af.MAX_POS_AGE_S:
                continue
            t, old = t_now - float(seen), self.fixes.get(hx)
            if old is not None and t <= old.t + 0.5:
                continue
            alt = a.get("alt_baro", a.get("alt_geom"))
            ground = alt == "ground"
            alt = 0.0 if ground else float(alt) if alt is not None else old.alt if old else 0.0
            gs, trk = a.get("gs"), a.get("track", a.get("true_heading"))
            if gs is None or trk is None:
                if old is None:
                    continue
                gs = af.speed_between(old, t, lat, lon) if gs is None else gs
                if trk is None:
                    trk = af.bearing(old.lat, old.lon, lat, lon) if t - old.t >= af.MIN_SPEED_GAP_S else old.trk
            accel = min(3.0, max(-3.0, (float(gs) - old.gs) / (t - old.t))) if old is not None and 5 <= t - old.t <= 120 else 0.0
            sel = a.get("nav_altitude_fms", a.get("nav_altitude_mcp"))
            tr = af.Track(hx, t, float(lat), float(lon), alt, float(gs), float(trk), accel=accel,
                          vr=af.sane_vr(a.get("geom_rate", a.get("baro_rate")) or 0.0), on_ground=ground,
                          sel_alt=float(sel) if sel is not None else math.nan, flight=(a.get("flight") or "").strip().upper())
            if not tr.flight and old is not None and t - old.t < 300:
                tr.flight = old.flight                     # not every message has it
            tr.phase = af.classify(tr)
            self.fixes[hx] = tr
            self.rows.pop(hx, None)
            self.new.append(hx)

    def drop(self, hx):
        for d in (self.fixes, self.rows, self.ids):
            d.pop(hx, None)

    def expire(self, now):
        for hx in [h for h, tr in self.fixes.items() if now - tr.t > self.af.MAX_STALE_S]:
            self.drop(hx)

    def airframe(self, hx):
        """What ADS-B and the community aircraft database say it is."""
        inf = self.fc.info.get(hx)
        rec = (self.fc.db.by_hex(hx) if self.fc.db is not None else None) or {}
        return inf, inf.get("r") or rec.get("r"), inf.get("t") or rec.get("t"), int(inf.get("dbFlags") or 0) | int(rec.get("dbFlags") or 0)

    def _row(self, hx, tr):
        inf, reg, typ, bits = self.airframe(hx)
        flags = self.af.AircraftInfo.flag_names(bits)
        if self.fc.blocked({"hex": hx, "reg": reg, "flight": tr.flight, "known": bool(reg or typ), "flags": flags}):
            return None
        uid = self.ids.setdefault(hx, f"{hx}-{(reg or '').replace('-', '').upper() or '?'}-{typ or '?'}")
        return self._public(self.fc, uid, tr, self.fc.public_call(tr.flight, reg), typ, inf, flags)

    def _public(self, side, uid, tr, call, typ, inf, flags):
        i = side.anon.id(uid)                              # sent as "hex" too, which clients of this kind of API go by
        return Row(clean({"id": i, "hex": i, "flight": call, "t": typ, "desc": inf.get("desc"),
                          "squawk": anon.public_squawk(inf.get("squawk")), "category": inf.get("category"),
                          "emergency": inf.get("emergency"), "flags": self.af.AircraftInfo.public_flags(flags),
                          "phase": tr.phase, "fix": fix_list(tr)}), tr)

    def published(self, now, line_max, linked):
        """linked: the addresses confirmed on a route, which are shown longer between fixes."""
        listing = (self.fc.gate.version if self.fc.gate is not None else None, self.fc.anon.version)
        for hx, tr in self.fixes.items():
            if now - tr.t > (self.af.MAX_STALE_S if hx in linked else line_max):
                continue
            c = self.rows.get(hx)
            if c is None or c[0] != listing:
                c = self.rows[hx] = (listing, self._row(hx, tr))
            if c[1] is not None:
                yield hx, c[1]


    def listed(self, now, line_max):
        """LADD aircraft, from AdsbOnly: ADS-B alone, never matched, never a route. Only when show_listed is on."""
        side = self.fc.adsb_only
        if not self.fc.show_listed or side is None:
            return
        for hx, tr in side.tracks.items():
            if now - tr.t > line_max or hx in self.fixes:
                continue
            c = tr.__dict__.get("_row")
            if c is None or c[0] != side.anon.version:
                inf = side.identity(tr)
                c = tr.__dict__["_row"] = (side.anon.version, self._public(
                    side, side.uid(tr, inf), tr, side.public_call(tr.flight, inf.get("r")), inf.get("t"), inf,
                    self.af.AircraftInfo.flag_names(inf.get("dbFlags"))))
            yield hx, c[1]


class Link:
    __slots__ = ("cs", "agree", "against", "confirmed", "tr", "js", "ids")

    def __init__(self, cs):
        self.cs, self.agree, self.against, self.confirmed = cs, 0, 0, False
        self.tr = None               # a copy of the ADS-B fix with the route ahead of it, or None while it's off the route
        self.js = None
        self.ids = 0                 # anon version js was made with

    def vote(self, yes):
        if yes:
            self.agree, self.against = self.agree + 1, 0
            self.confirmed = self.confirmed or self.agree >= CONFIRM
        else:
            self.agree, self.against = 0, self.against + 1


class Links:
    """Which aircraft flies which flight plan.

    A plan is a candidate when it has the aircraft's ICAO address or callsign, or, for an aircraft that sends no callsign,
    when its radar fix is where the aircraft is. Then every fix votes, ADS-B or radar: an ADS-B fix agrees when it is near the
    route and heading along it (swim_ingest.build_path: 8 NM, 45 degrees), a radar fix when it is where the ADS-B aircraft is.
    CONFIRM votes in a row put the aircraft on the route; RELEASE votes against in a row end the match."""

    def __init__(self, fc, af, faa, adsb):
        self.fc, self.af, self.faa, self.adsb = fc, af, faa, adsb
        self.by_hex = {}
        self.owner = {}              # callsign of the plan -> ICAO address of the aircraft flying it

    def _drop(self, hx):
        ln = self.by_hex.pop(hx, None)
        if ln is not None and self.owner.get(ln.cs) == hx:
            del self.owner[ln.cs]

    def _apart(self, a, r):
        """Distance (NM), track difference between an ADS-B aircraft moved to the radar fix's time and that fix."""
        la, lo, _ = self.af.destination(a.lat, a.lon, a.trk, a.gs * (r.t - a.t) / 3600.0)
        return float(self.af.haversine_nm(la, lo, r.lat, r.lon)), abs(float(self.af.wrap180(a.trk - r.trk)))

    def _nearby(self, tr, grid):
        """The one radar flight that is where this aircraft is, or None if there is none, or more than one."""
        best = []
        ci, cj = math.floor(tr.lat), math.floor(tr.lon)
        for i in (ci - 1, ci, ci + 1):
            for j in (cj - 1, cj, cj + 1):
                for r in grid.get((i, j), ()):
                    if r.flight in self.owner or abs(r.t - tr.t) > PAIR_S or abs(r.alt - tr.alt) > NEAR_FT or abs(r.gs - tr.gs) > NEAR_KT:
                        continue
                    d, turn = self._apart(tr, r)
                    if d <= NEAR_NM and turn <= NEAR_TRK:
                        best.append(r.flight)
        return best[0] if len(best) == 1 else None

    def _withheld(self, tr):
        """It uses the call sign of an aircraft on the LADD list, so it may be that aircraft under another address: no FAA
        data for it."""
        return self.fc.gate is not None and self.fc.gate.faa_listed(tr.hex, tr.flight)

    def _candidate(self, tr, grid):
        fp = self.fc.swim.plan_for(tr.hex, tr.flight)
        if fp is not None and not (fp.hex and fp.hex != tr.hex):
            return fp
        # By position only when it sends no callsign, and never for a privacy address: that would undo what it's for
        if tr.flight or tr.on_ground or self.adsb.airframe(tr.hex)[3] & 4:
            return None
        cs = self._nearby(tr, grid())
        return self.fc.swim.store.get(callsign=cs) if cs else None

    def update(self, now):
        fc, af = self.fc, self.af
        new, self.adsb.new = dict.fromkeys(self.adsb.new), []
        if fc.swim is None or not fc.swim.store.by_call:   # no FAA data, or it had to stop being used
            self.by_hex, self.owner = {}, {}
            return
        plans = fc.swim.store.by_call
        for hx, ln in list(self.by_hex.items()):
            fp = plans.get(ln.cs)
            if hx not in self.adsb.fixes or fp is None or fp.closed or self._withheld(self.adsb.fixes[hx]):
                self._drop(hx)
        cells = {}

        def grid():
            if not cells:
                cells[None] = ()
                for r in self.faa.fixes.values():
                    if now - r.t <= 2 * PAIR_S:
                        cells.setdefault((math.floor(r.lat), math.floor(r.lon)), []).append(r)
            return cells

        batch = []
        for hx in new:
            tr = self.adsb.fixes.get(hx)
            if tr is None:
                continue
            ln = self.by_hex.get(hx)
            by_id = fc.swim.plan_for(hx, tr.flight)
            if ln is not None and by_id is not None and by_id.callsign != ln.cs and tr.flight == by_id.callsign:
                self._drop(hx)                             # it's on another flight now
                ln = None
            fp = None if self._withheld(tr) else plans.get(ln.cs) if ln is not None else self._candidate(tr, grid)
            if fp is None:
                continue
            other = self.owner.get(fp.callsign)
            if other is not None and other != hx:
                if self.by_hex[other].confirmed or tr.flight != fp.callsign:
                    continue
                self._drop(other)
            if ln is None:
                ln = self.by_hex[hx] = Link(fp.callsign)
                self.owner[fp.callsign] = hx
            batch.append((ln, tr, fp))
        if batch:
            paths = fc.swim.paths_for_plans([(fp, tr.lat, tr.lon, tr.trk, tr.on_ground) for _, tr, fp in batch])
            for (ln, tr, fp), p in zip(batch, paths):
                ln.js = None
                ln.tr = None
                if not tr.on_ground:
                    ln.vote(p is not None)
                if p is not None:
                    ln.tr = c = af.replace(tr, hist=None, route=p)      # a copy: the ADS-B layer's own fix stays as it was
                    if math.isnan(c.sel_alt) and fp.assigned_alt:
                        c.sel_alt = float(fp.assigned_alt)
                    c.dep, c.arr = fc.swim.store.airports(fp, now, True)
                    af.forecast_landing(c, fc.runways, c.dep, c.arr)
                    c.phase = af.classify(c)
        for cs in self.faa.new:                                          # radar fixes vote too
            hx = self.owner.get(cs)
            a, r = self.adsb.fixes.get(hx), self.faa.fixes[cs]
            if a is None or abs(r.t - a.t) > PAIR_S or a.on_ground:
                continue
            d, turn = self._apart(a, r)
            ln = self.by_hex[hx]
            if d <= PAIR_NM and turn <= PAIR_TRK and r.route is not None:
                ln.vote(True); ln.js = None
            elif d > APART_NM:
                ln.vote(False); ln.js = None
        for hx, ln in list(self.by_hex.items()):
            if ln.against >= RELEASE:
                self._drop(hx)

    def row(self, hx, now):
        """The link as published: on: whether it's confirmed and on the route now."""
        ln = self.by_hex[hx]
        if ln.js is None or ln.ids != self.fc.anon.version:
            on = ln.confirmed and ln.tr is not None
            ln.ids = self.fc.anon.version
            doc = {"faa": faa_id(self.fc, ln.cs), "flight": self.fc.public_call(ln.cs, self.adsb.airframe(hx)[1]), "on": on}
            if on:
                sel = ln.tr.sel_alt
                doc.update(course(self.af, ln.tr), dep=ln.tr.dep, arr=ln.tr.arr, phase=ln.tr.phase, sel=None if math.isnan(sel) else round(sel))
            ln.js = json.dumps(clean(doc), separators=(",", ":"))
        return ln.js

    def on_route(self, now):
        return {hx for hx, ln in self.by_hex.items() if ln.confirmed and ln.tr is not None and now <= ln.tr.end + self.af.LANDED_GRACE_S}


class Layers:
    def __init__(self, fc, af):
        self.fc, self.af = fc, af
        self.faa, self.adsb = FaaLayer(fc, af), AdsbLayer(fc, af)
        self.links = Links(fc, af, self.faa, self.adsb)

    def update(self, now):
        self.adsb.expire(now)
        self.faa.update(now)
        self.links.update(now)

    def data(self, now):
        """What layers.npz holds: a header, every record's JSON, and each record's fix for picking an area."""
        fc, af = self.fc, self.af
        fc.anon.roll(now)
        line_max = fc.observed_max_s(now)
        on = self.links.on_route(now)
        faa = list(self.faa.published(now, line_max))
        adsb = list(self.adsb.published(now, line_max, on))
        adsb += self.adsb.listed(now, line_max)
        geos = {}
        at = {cs: i for i, (cs, _) in enumerate(faa)}
        links, partner, lroute = [], [], []
        for hx, _ in adsb:
            ln = self.links.by_hex.get(hx)
            # only name a flight the FAA layer may show, or one the aircraft itself says it is
            show = ln is not None and (ln.cs in at or ln.cs == self.adsb.fixes[hx].flight)
            links.append(self.links.row(hx, now) if show else "")
            partner.append(at.get(ln.cs, -1) if show else -1)
            geo = ln.tr.route.geo if show and ln.confirmed and ln.tr is not None else None
            lroute.append(route_id(geo) if geo is not None else "")
            if geo is not None:
                geos[lroute[-1]] = geo
        froute = []
        for _, r in faa:
            froute.append(route_id(r.geo) if r.geo is not None else "")
            if r.geo is not None:
                geos[froute[-1]] = r.geo
        t = np.arange(af.ErrorModel.NBINS)
        head = {"generated": round(now, 1), "anonymous": True, "max_age_s": af.MAX_STALE_S, "line_max_s": round(line_max, 1),
                "sigma_step_s": af.ErrorModel.BIN_S,
                "sigma": {p: [round(float(v), 2) for v in np.sqrt(fc.err.curve(p)[t])] for p in af.PHASES},
                "radar_age_s": {p: round(v, 1) for p, v in fc.radar_ages.items()},
                "adsb_credit": fc.credit()}            # feed_server.py moves it to "attribution"
        rows = [r for _, r in faa] + [r for _, r in adsb]
        return {"head": head, "faa": [r.js for _, r in faa], "adsb": [r.js for _, r in adsb], "hex": [r.id for _, r in adsb],
                "links": links, "partner": np.array(partner, np.int32), "froute": froute, "lroute": lroute,
                "routes": {k: self._points(g) for k, g in geos.items()},
                "pos": np.array([(r.t, r.lat, r.lon, r.gs) for r in rows], float).reshape(len(rows), 4)}

    @staticmethod
    def _points(geo):
        if geo.js is None:
            geo.js = json.dumps(route_points(geo), separators=(",", ":"))
        return geo.js

    def write(self, path, now):
        self.update(now)
        d = self.data(now)
        text = json.dumps({k: d[k] for k in ("head", "faa", "adsb", "hex", "links", "froute", "lroute", "routes")}, separators=(",", ":"))
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            np.savez(f, text=np.frombuffer(text.encode(), np.uint8), partner=d["partner"], pos=d["pos"])
        os.replace(tmp, path)
