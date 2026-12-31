"""MSCLO Traffic: FAA and ADS-B kept apart, matched to flight plans, and worked out by the client. No network."""
import json, math, os, shutil, subprocess, sys, tempfile, time, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
import numpy as np
import adsb_forecaster as af
import feed_server, layers, swim_ingest
from test_ladd import Base, HX, LISTED, NOW, OTHER

HERE = os.path.dirname(os.path.abspath(__file__))
CLIENT = os.path.join(HERE, "..", "clients", "msclo-traffic.js")
VECTORS = os.path.join(HERE, "traffic_vectors.json")


def node(script, data):
    r = subprocess.run(["node", "--input-type=module", "-e", f'import * as T from {json.dumps("file://" + os.path.abspath(CLIENT))};'
                        'let s="";for await(const c of process.stdin)s+=c;const d=JSON.parse(s);' + script],
                       input=json.dumps(data), capture_output=True, text=True)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


class World(Base):
    """An aircraft on KSFO..KJFK, which here is a line at 40 N from 101 W to 98 W."""
    def setUp(self):
        super().setUp()
        self.f = self.fusion()
        self.fc = af.Forecaster(clock=lambda: self.t, swim=self.f, gate=self.f.gate)
        self.f.nav.add("KSFO", 40.0, -101.0); self.f.nav.add("KJFK", 40.0, -98.0)
        self.L = self.fc.layers

    def plan(self, cs, hx="", **kw):
        self.f.store.upsert(cs, hex=hx, route="KSFO..KJFK", dep="KSFO", arr="KJFK", **kw)

    def radar(self, cs, lon, lat=40.0, trk=90.0, alt=34000, gs=400.0, **kw):
        self.plan(cs, pos_t=self.t, pos_lat=lat, pos_lon=lon, pos_alt=alt, pos_gs=gs, pos_trk=trk, **kw)

    def adsb(self, hx, flight, lon, lat=40.0, trk=90.0, **kw):
        self.fc.ingest(self.fc.cands[0], {"now": self.t * 1000, "ac": [
            {"hex": hx, "flight": flight, "r": "N1" + hx[:3].upper(), "t": "B738", "lat": lat, "lon": lon, "seen_pos": 0, "alt_baro": 34000,
             "gs": 400, "track": trk, **kw}]}, self.t)

    def data(self):
        self.L.update(self.t)
        d = self.L.data(self.t)
        name = self.names()                                # the tests know who is who; what is published doesn't say
        faa, adsb = [json.loads(x) for x in d["faa"]], [json.loads(x) for x in d["adsb"]]
        return {"faa": {name[x["id"]]: x for x in faa}, "adsb": {name[x["id"]]: x for x in adsb},
                "links": {name[h]: json.loads(x) for h, x in zip(d["hex"], d["links"]) if x}, "routes": d["routes"], "raw": d}

    def names(self):
        a, side = self.fc.anon, self.fc.adsb_only
        return {**{layers.faa_id(self.fc, cs): cs for cs in self.L.faa.fixes}, **{a.id(u): h for h, u in self.L.adsb.ids.items()},
                **{a.id(u): h for h, u in side.uids.items()}}

    def lon(self, k):
        return -100.5 + k * 400 * 20 / 3600 / (60 * math.cos(math.radians(40)))      # 400 kt, 20 s apart


class Matching(World):
    def test_on_its_route_after_three_fixes_in_a_row(self):
        self.plan("DAL1")
        on = []
        for k in range(4):
            self.t += 20
            self.adsb("abc001", "DAL1", self.lon(k))
            on.append(self.data()["links"]["abc001"]["on"])
        self.assertEqual(on, [False, False, True, True])
        d = self.data()
        self.assertEqual((d["links"]["abc001"]["next"], d["links"]["abc001"]["arr"]), (1, "KJFK"))
        self.assertEqual(json.loads(d["routes"][d["links"]["abc001"]["route"]]), [[40.0, -101.0], [40.0, -98.0]])

    def test_radar_fixes_count(self):
        self.t += 20
        self.adsb("abc001", "DAL1", self.lon(0)); self.radar("DAL1", self.lon(0))
        self.assertFalse(self.data()["links"]["abc001"]["on"])
        self.t += 20
        self.radar("DAL1", self.lon(1))
        self.assertTrue(self.data()["links"]["abc001"]["on"])

    def test_a_fix_off_the_route_is_a_straight_line_and_three_end_the_match(self):
        self.plan("DAL1")
        for k in range(3):
            self.t += 20
            self.adsb("abc001", "DAL1", self.lon(k)); self.data()
        self.t += 20
        self.adsb("abc001", "DAL1", self.lon(3), lat=40.3, trk=0)
        self.assertFalse(self.data()["links"]["abc001"]["on"])
        self.t += 20
        self.adsb("abc001", "DAL1", self.lon(4))                   # back on it: no need to prove itself again
        self.assertTrue(self.data()["links"]["abc001"]["on"])
        for k in range(5, 8):
            self.t += 20
            self.adsb("abc001", "DAL1", self.lon(k), lat=40.4, trk=0); d = self.data()
        self.assertNotIn("abc001", d["links"])

    def test_by_position_when_it_sends_no_callsign(self):
        for k in range(3):
            self.t += 20
            self.adsb("abc001", "", self.lon(k)); self.radar("DAL1", self.lon(k)); d = self.data()
        self.assertEqual((d["links"]["abc001"]["flight"], d["links"]["abc001"]["on"]), ("DAL1", True))

    def test_not_by_position_when_two_flights_fit_or_for_a_privacy_address(self):
        for two, flags in ((True, 0), (False, 4)):
            self.setUp()
            for k in range(4):
                self.t += 20
                self.adsb("abc001", "", self.lon(k), dbFlags=flags); self.radar("DAL1", self.lon(k))
                if two:
                    self.radar("DAL2", self.lon(k), lat=40.01)
                d = self.data()
            self.assertEqual(d["links"], {})

    def test_another_aircraft_using_the_callsign(self):
        self.plan("DAL1", "abc999")
        for k in range(4):
            self.t += 20
            self.adsb("abc001", "DAL1", self.lon(k)); d = self.data()
        self.assertEqual(d["links"], {})
        self.assertIn("abc001", d["adsb"])


class Apart(World):
    def fly(self, faa, adsb):
        self.setUp()
        for k in range(5):
            self.t += 20
            if adsb:
                self.adsb("abc001", "DAL1", self.lon(k) + 0.01)
                self.adsb(HX[LISTED], LISTED, self.lon(k), r=LISTED)
            if faa:
                self.radar("DAL1", self.lon(k)); self.radar(LISTED, self.lon(k)); self.radar("EJA1", self.lon(k), hx=HX[LISTED])
            d = self.data()
        return d

    def test_neither_layer_changes_with_the_other(self):
        salt = os.urandom(32)
        runs = []
        for k in ((1, 1), (1, 0), (0, 1)):
            with mock.patch("anon.os.urandom", lambda n: salt[:n]):      # the same ids each time, to compare
                runs.append(self.fly(*k))
        both, faa, adsb = runs
        self.assertEqual(json.dumps(both["faa"]), json.dumps(faa["faa"]))
        self.assertEqual(json.dumps(both["adsb"]), json.dumps(adsb["adsb"]))
        self.assertTrue(both["links"]["abc001"]["on"])
        self.assertEqual((faa["links"], adsb["links"]), ({}, {}))
        self.assertNotIn("hex", both["faa"]["DAL1"])
        for k in ("route", "dep", "arr", "next"):
            self.assertNotIn(k, both["adsb"]["abc001"])
        self.assertTrue(all(tr.route is None and not tr.dep for tr in self.L.adsb.fixes.values()))

    def test_listed_aircraft_are_nowhere(self):
        d = self.fly(1, 1)
        self.assertEqual((set(d["faa"]), set(d["adsb"]), set(d["links"])), ({"DAL1"}, {"abc001"}, {"abc001"}))
        text = json.dumps({k: v for k, v in d["raw"].items() if k not in ("pos", "partner")})
        for word in (LISTED, HX[LISTED], "EJA1"):
            self.assertNotIn(word, text)

    def test_listed_aircraft_are_straight_lines_when_switched_on(self):
        rows = []
        for faa in (1, 0):
            with mock.patch("anon.os.urandom", lambda n: b"s" * n):
                self.fly(faa, 1)
            self.fc.show_listed = True
            d = self.data()
            rows.append(json.dumps(d["adsb"][HX[LISTED]]))
            self.assertNotIn(HX[LISTED], d["links"])
            for word in ("ladd", "flight", LISTED, HX[LISTED]):
                self.assertNotIn(word, rows[-1])
        self.assertEqual(*rows)                            # the same with FAA data or without

    def test_listed_later(self):
        self.fly(1, 1)
        self.write_list(f"{LISTED} N1ABC\nREG,DAL1\n,DAL1")
        self.f.gate.refresh(self.t); self.fc._strip_listed()
        d = self.data()
        self.assertEqual((d["faa"], d["adsb"], d["links"]), ({}, {}, {}))

    def test_faa_data_switched_off(self):
        self.fly(1, 1)
        os.utime(self.path("list.txt"), (0, 0))
        self.f.gate.refresh(self.t); self.fc._strip_listed()
        d = self.data()
        self.assertEqual((d["faa"], d["links"], set(d["adsb"])), ({}, {}, {"abc001"}))


class Server(World):
    def test_answers(self):
        self.t = time.time() - 60
        for k in range(3):
            self.t += 20
            self.adsb("abc001", "DAL1", self.lon(k)); self.adsb("abc002", "N1ABC", -80.0, lat=30.0); self.radar("DAL1", self.lon(k))
            self.L.write(self.path("layers.npz"), self.t)
        tr = feed_server.Tracks(self.path("layers.npz")); tr.refresh()
        now = self.t + 1
        near, everything = json.loads(tr.body((40.0, -100.4, 30), now)), json.loads(tr.body(None, now))
        self.assertEqual(([self.names()[a["id"]] for a in near["adsb"]], len(near["faa"]), len(near["routes"])), (["abc001"], 1, 1))
        self.assertEqual(len(everything["adsb"]), 2)
        self.assertNotIn("routes", json.loads(tr.body(None, now, False)))
        # picked before it gets there: 400 kt covers 13 NM in the two minutes ahead
        self.assertEqual(len(json.loads(tr.body((40.0, -100.0, 5), now))["adsb"]), 1)
        self.assertEqual(len(json.loads(tr.body((40.0, -99.0, 5), now))["adsb"]), 0)

    def test_request_types(self):
        def kind(path):
            for rx, k in feed_server.ROUTES:
                m = rx.match(path)
                if m:
                    return feed_server.request_type(k, path, m)
        self.assertEqual([kind("/v2/traffic/40.7/-73.9/40"), kind("/v2/traffic/all"), kind("/v2/traffic/routes/0123456789ab")], ["traffic", "traffic-all", "routes"])


def vectors():
    """Worked answers from the forecaster's own code, for ports of the client."""
    rng = np.random.default_rng(7)
    fc = af.Forecaster(clock=lambda: NOW, runways=af.Runways(None))
    leads, cases, trs = [0, 7.5, 15, 60, 300, 900, 1800], [], []
    for n in range(40):
        la, lo = rng.uniform(28, 46), rng.uniform(-118, -78)
        pts, brg = [(la, lo, "")], rng.uniform(0, 360)
        for _ in range(rng.integers(2, 9)):
            brg += rng.uniform(-40, 40)
            a, b, _x = af.destination(pts[-1][0], pts[-1][1], brg, rng.uniform(15, 150))
            pts.append((round(float(a), 4), round(float(b), 4), ""))
        geo = swim_ingest.route_geometry(pts)
        f = rng.uniform(0.1, 0.6)
        la, lo = swim_ingest.gc_interp(*pts[0][:2], *pts[1][:2], f)
        la, lo, _x = af.destination(la, lo, rng.uniform(0, 360), rng.uniform(0, 2))
        trk = swim_ingest.gc_brg(la, lo, *pts[1][:2])
        tr = af.Track("a", NOW, round(float(la), 5), round(float(lo), 5), float(rng.integers(3000, 39000)), round(rng.uniform(150, 520), 1), round(trk, 1),
                      vr=float(rng.integers(-2500, 2500)), accel=round(rng.uniform(-1, 1), 3), sel_alt=float(rng.integers(3000, 39000)) if n % 3 else math.nan)
        tr.route = swim_ingest.build_path(tr.lat, tr.lon, tr.trk, pts, geo)
        if tr.route is None:
            continue
        if n % 8 == 0:
            tr.land, tr.end = (round(tr.lat + 0.1, 5), tr.lon, 600.0), NOW + 200
        trs.append((tr, pts))
    lat, lon, alt = fc.report_leads([t for t, _ in trs], NOW, leads)
    for i, (tr, pts) in enumerate(trs):
        cases.append({"fix": layers.fix_list(tr), "route": [[p[0], p[1]] for p in pts], "next": tr.route.nxt,
                      "land": tr.land, "end": tr.end if tr.land else None, "kind": "route",
                      "at": [[ld, round(a, 6), round(b, 6), round(c, 1)] for ld, a, b, c in zip(leads, lat[i].tolist(), lon[i].tolist(), alt[i].tolist())]})
    for tr, _ in trs[:10]:                                 # straight lines
        at = []
        for ld in leads:
            a, b, _x = af.destination(tr.lat, tr.lon, tr.trk, tr.gs * ld / 3600)
            c = float(af.altitude_v(np.array([tr.alt]), np.array([tr.vr]), np.array([tr.sel_alt]), np.array([False]), np.array([ld]))[0])
            at.append([ld, round(float(a), 6), round(float(b), 6), round(c, 1)])
        cases.append({"fix": layers.fix_list(tr), "kind": "line", "at": at})
    return cases


@unittest.skipUnless(shutil.which("node"), "needs Node.js")
class Client(World):
    def test_the_client_agrees_with_the_forecaster(self):
        with open(VECTORS) as fh:
            cases = json.load(fh)
        self.assertEqual(json.loads(json.dumps(vectors())), cases)       # rewrite with: python3 tests/test_layers.py --write
        got = node("console.log(JSON.stringify(d.map(c=>{const w=c.kind=='route'?T.wayAhead(c.fix,c.route,c.next):null;"
                   "return c.at.map(([h])=>{const p=T.position(c.fix,c.fix[0]+h,w,c.land,c.end);return [p.lat,p.lon,p.alt]})})))", cases)
        worst = max(float(af.haversine_nm(a[1], a[2], g[0], g[1])) for c, r in zip(cases, got) for a, g in zip(c["at"], r))
        self.assertLess(worst, 0.001)
        self.assertLess(max(abs(a[3] - g[2]) for c, r in zip(cases, got) for a, g in zip(c["at"], r)), 1)

    def test_one_aircraft_from_both_layers(self):
        for k in range(4):
            self.t += 20
            self.adsb("abc001", "DAL1", self.lon(k)); self.radar("DAL1", self.lon(k)); self.radar("UAL2", self.lon(k), lat=40.05)
            self.adsb("abc003", "N1ABC", -90.0, lat=35.0, alt_baro=4000, gs=120)
            self.L.write(self.path("layers.npz"), self.t)
        tr = feed_server.Tracks(self.path("layers.npz")); tr.refresh()
        doc = json.loads(tr.body(None, self.t))
        run = lambda doc, t: {a.get("flight") or "private": a for a in node("const t=new T.Traffic();t.load(d.doc);console.log(JSON.stringify(t.at(d.t)))", {"doc": doc, "t": t})}
        got = run(doc, self.t + 30)
        self.assertEqual({k: (a["kind"], a["source"]) for k, a in got.items()},
                         {"DAL1": ("route", "adsb"), "UAL2": ("route", "radar"), "private": ("line", "adsb")})
        self.assertAlmostEqual(got["DAL1"]["lon"], self.lon(4.5), delta=0.002)
        self.assertAlmostEqual(got["private"]["lon"], -90 + 1 / (60 * math.cos(math.radians(35))), delta=0.001)     # 120 kt for 30 s = 1 NM
        self.assertEqual(set(run(doc, self.t + 600)), {"DAL1", "UAL2"})      # a straight line isn't trusted for long
        # a newer radar fix takes over once ADS-B is old enough
        self.t += 60
        self.radar("DAL1", self.lon(7)); self.L.write(self.path("layers.npz"), self.t); tr.refresh()
        self.assertEqual(run(json.loads(tr.body(None, self.t)), self.t)["DAL1"]["source"], "radar")


if __name__ == "__main__":
    if "--write" in sys.argv:
        with open(VECTORS, "w") as fh:
            fh.write("[\n" + ",\n".join(json.dumps(c, separators=(",", ":")) for c in vectors()) + "\n]\n")
    else:
        unittest.main()
