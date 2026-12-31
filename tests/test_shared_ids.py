"""Two aircraft under one ICAO address or callsign, and the ICAO-registration-type identifier. No network."""
import os, sys, unittest
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import adsb_forecaster as af
import swim_ingest

NOW = 1_798_243_200.0
NJ, HOUSTON = (40.5, -74.6), (29.9, -95.1)
HX = "c01cb7"


class DB:
    def __init__(self, **recs):
        self.recs = {hx: {"hex": hx, "r": r, "t": t, "dbFlags": fl} for hx, (r, t, fl) in recs.items()}

    def by_hex(self, hx):
        return self.recs.get(hx)

    def by_reg(self, reg):
        return next((v for v in self.recs.values() if v["r"].replace("-", "") == reg), None)


class Swim:
    ladd, cfg = None, {"nasr_dir": "nasr"}

    def __init__(self):
        self.plans, self.now = {}, []
        self.store = NS(recent_positions=lambda now: self.now, airports=lambda *a: ("", ""), upsert=lambda *a, **k: None)

    def plan_for(self, hx, callsign):
        return self.plans.get(callsign)

    def paths_for_plans(self, items):
        return [None] * len(items)


class Shared(unittest.TestCase):
    def setUp(self):
        self.t, self.swim = NOW, Swim()
        self.fc = af.Forecaster(clock=lambda: self.t, swim=self.swim)
        self.fc.db = DB(c01cb7=("C-FKWS", "B38M", 0))

    def radar(self, callsign, pos, hx=HX, actype="", dt=20):
        self.t += dt
        fp = NS(hex=hx, callsign=callsign, pos_t=self.t, pos_lat=pos[0], pos_lon=pos[1], pos_trk=90.0, pos_gs=400.0,
                pos_alt=34000, assigned_alt=None, actype=actype, dep="", arr="")
        self.swim.plans[callsign] = self.swim.plans.get(callsign) or NS(hex=hx, actype=actype, assigned_alt=None, dep="", arr="",
                                                                         callsign=callsign)
        self.swim.now = [fp]
        self.fc.merge_swim(self.t)

    def adsb(self, callsign, pos, hx=HX, dt=20):
        self.t += dt
        self.fc.ingest(self.fc.cands[0], {"now": self.t * 1000, "ac": [
            {"hex": hx, "flight": callsign, "lat": pos[0], "lon": pos[1], "seen_pos": 0, "alt_baro": 34000, "gs": 400, "track": 90}]}, self.t)

    def where(self):
        return {k: (tr.flight, round(tr.lat)) for k, tr in self.fc.tracks.items()}

    def test_two_flights_filed_under_one_address(self):
        for _ in range(3):
            self.adsb("WJA2903", NJ)
            self.radar("WJA2963", HOUSTON)
        self.assertEqual(self.where(), {HX: ("WJA2903", 40), "~WJA2963": ("WJA2963", 30)})

    def test_adsb_takes_its_own_address_back(self):
        self.radar("WJA2963", HOUSTON)
        self.assertEqual(set(self.fc.tracks), {HX})
        self.adsb("WJA2903", NJ)                                             # one report could be a bad position
        self.assertEqual(self.where(), {HX: ("WJA2963", 30)})
        self.adsb("WJA2903", (NJ[0], NJ[1] + 0.04))
        self.assertEqual(self.where(), {HX: ("WJA2903", 40), "~WJA2963": ("WJA2963", 30)})

    def test_one_callsign_used_in_two_places(self):
        for _ in range(3):
            self.radar("TFC", NJ)
            self.radar("TFC", HOUSTON)
        self.assertEqual(self.where(), {HX: ("TFC", 40), "~TFC": ("TFC", 30)})

    def test_one_callsign_in_two_places_and_no_address(self):
        for _ in range(3):
            self.radar("TFC", NJ, hx="")
            self.radar("TFC", HOUSTON, hx="")
        self.assertEqual(self.where(), {"~TFC": ("TFC", 40), "~TFC#2": ("TFC", 30)})

    def test_registration_and_type_decide_who_keeps_the_address(self):
        self.fc.db = DB(c01cb7=("N60561", "AT5T", 0))
        self.radar("TFC1", HOUSTON)
        self.radar("AAL12", NJ, actype="AT5T")
        self.assertEqual(self.where()[HX], ("AAL12", 40))                    # the type matches
        self.radar("N60561", (35.0, -110.0))
        self.assertEqual(self.where()[HX], ("N60561", 35))                   # the registration matches
        self.assertEqual(set(self.fc.tracks), {HX, "~TFC1", "~AAL12"})

    def test_same_callsign_and_type_crossing_close_together(self):
        """As once seen near Phoenix: one arriving, one departing. Their addresses keep them apart, on radar too."""
        other, arr, dep = "a1b2c3", (33.4, -112.0), (33.4, -111.95)
        self.fc.db = DB(c01cb7=("N1AA", "A321", 0), a1b2c3=("N2AA", "A321", 0))
        self.adsb("AAL12", arr); self.adsb("AAL12", dep, hx=other)
        store = swim_ingest.FlightPlanStore(None)
        for gufi, hx, pos in (("g1", HX, arr), ("g2", other, dep)):
            store.upsert("AAL12", gufi=gufi, hex=hx, pos_t=self.t + 60, pos_lat=pos[0], pos_lon=pos[1])
            self.radar("AAL12", pos, hx=store.get("AAL12").hex, dt=30)
        self.assertEqual({k: (tr.lon, tr.src) for k, tr in self.fc.tracks.items()},
                         {HX: (-112.0, "swim"), other: (-111.95, "swim")})
        self.assertEqual({r["id"] for r in self.fc.snapshot(self.t)}, {"c01cb7-N1AA-A321", "a1b2c3-N2AA-A321"})

    def test_a_late_position_is_still_the_same_plane(self):
        self.adsb("WJA2903", NJ)
        self.radar("WJA2903", (NJ[0] + 0.4, NJ[1]))                          # 24 NM off after 20 s
        self.assertEqual(set(self.fc.tracks), {HX})

    def test_identifier(self):
        self.adsb("WJA2903", NJ)
        self.radar("WJA2963", HOUSTON, actype="B38M")
        ids = {r["flight"]: (r["id"], r["hex"], r["reg"]) for r in self.fc.snapshot(self.t)}
        self.assertEqual(ids, {"WJA2903": ("c01cb7-CFKWS-B38M", HX, "C-FKWS"), "WJA2963": ("~WJA2963-?-B38M", None, None)})
        self.assertEqual({m["id"] for m in self.fc.feed_data(self.t)[0]["aircraft"]}, {self.fc.anon.id(v[0]) for v in ids.values()})

    def test_identifier_stays_when_details_arrive_later(self):
        self.fc.db = DB()
        self.adsb("WJA2903", NJ)
        first = self.fc.snapshot(self.t)[0]["id"]
        self.fc.db = DB(c01cb7=("C-FKWS", "B38M", 0))
        self.adsb("WJA2903", NJ)
        self.assertEqual((first, self.fc.snapshot(self.t)[0]["id"]), ("c01cb7-?-?", "c01cb7-?-?"))
        self.t += 3600
        self.fc.expire(self.t)
        self.assertEqual(self.fc.uids, {})

    def test_ladd_hides_both(self):
        self.fc.db = DB(c01cb7=("N123AB", "B38M", 8))
        self.adsb("WJA2903", NJ)
        self.radar("WJA2963", HOUSTON)
        self.assertEqual(len(self.fc.tracks), 2)
        self.assertEqual(self.fc.feed_data(self.t)[0]["aircraft"], [])


class Plans(unittest.TestCase):
    def test_a_flight_gets_its_own_plan_when_two_share_an_address(self):
        store = swim_ingest.FlightPlanStore(None)
        store.upsert("WJA2903", hex=HX, dep="MDPC")
        store.upsert("WJA2963", hex=HX, dep="MMUN")
        self.assertEqual(store.get("WJA2903", HX).dep, "MDPC")
        self.assertEqual(store.get("WJA2963", HX).dep, "MMUN")
        self.assertEqual(store.get("OTHER", HX).dep, "MMUN")                 # by address, as before


if __name__ == "__main__":
    unittest.main()
