"""Aircraft on the FAA's LADD list are dropped from the FAA data as it arrives. Made-up list, no network."""
import json, os, sqlite3, sys, tempfile, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import adsb_forecaster as af
import ladd, swim_ingest

NOW = 1_798_243_200.0
LISTED, FLAGGED, OTHER = "N123AB", "N55XY", "N301DN"           # on the list; in the community flags; neither
HX = {r: ladd.n_number_hex(r) for r in (LISTED, FLAGGED, OTHER)}


def sfdps(callsign, hx="", gufi="", reg="", pos="40.0 -100.0", t="2026-12-26T00:00:00Z"):
    ident = f'<aircraftDescription aircraftAddress="{hx.upper()}" registration="{reg}"/>'
    where = (f'<enRoute><position positionTime="{t}"><position><location><pos>{pos}</pos></location></position>'
             f'<altitude uom="FEET">34000</altitude><actualSpeed><surveillance>400</surveillance></actualSpeed>'
             f'<trackVelocity><x>400</x><y>0</y></trackVelocity></position></enRoute>') if pos else ""
    return (f'<flight source="TH" timestamp="{t}">{ident}<gufi>{gufi}</gufi><flightIdentification aircraftIdentification="{callsign}"/>'
            f'<departure departurePoint="KSFO"/><arrival arrivalPoint="KJFK"/><route nasRouteText="KSFO..KJFK"/>{where}</flight>')


def message(*flights):
    return "<MessageCollection>" + "".join(flights) + "</MessageCollection>"


class Base(unittest.TestCase):
    def setUp(self):
        self.t = NOW
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        self.dir = d.name
        self.write_list(f"Registration,Call sign\n{LISTED},\n,XYZ77\nC-GABC,\n")
        self.write_db((HX[FLAGGED], FLAGGED, 8), (HX[OTHER], OTHER, 0))

    def path(self, name):
        return os.path.join(self.dir, name)

    def write_list(self, text, age_days=1):
        with open(self.path("list.txt"), "w") as f:
            f.write(text)
        os.utime(self.path("list.txt"), (self.t - age_days * 86400,) * 2)

    def write_db(self, *rows):
        con = sqlite3.connect(self.path("db"))
        con.execute("CREATE TABLE IF NOT EXISTS ac (hex TEXT, r TEXT, t TEXT, flags INTEGER, rkey TEXT)")
        con.executemany("INSERT INTO ac VALUES (?,?,'B738',?,?)", [(h, r, fl, r) for h, r, fl in rows])
        con.commit(); con.close()

    def gate(self, **kw):
        return ladd.LaddGate(self.path("list.txt"), **{"db_path": self.path("db"), "log_path": self.path("log"),
                             "stats_path": self.path("stats"), "required": False, "min_regs": 1, "clock": lambda: self.t, **kw})

    def fusion(self, gate=None, **cfg):
        cfg = {**swim_ingest.CONFIG, "nasr_dir": "", "plans_file": self.path("plans.json"), "sample_dir": self.path("samples"), **cfg}
        return swim_ingest.SwimFusion(cfg, gate or self.gate())

    def log(self):
        with open(self.path("log")) as f:
            return [json.loads(x) for x in f]


class Addresses(unittest.TestCase):
    def test_known_registrations(self):
        for reg, hx in {"N1": "a00001", "N1A": "a00002", "N1AA": "a00003", "N10": "a0025a", "N99999": "adf7c7",
                        "N942SP": "ad1634", "N106": "a01afd", "N1186J": "a04d1e", "N12345": "a061d9"}.items():
            self.assertEqual(ladd.n_number_hex(reg), hx, reg)

    def test_every_registration_has_its_own_address(self):
        L, D = ladd._LETTERS, "0123456789"
        ends = [""] + list(L) + [a + b for a in L for b in L]
        regs = [f"N7{d}{e}" for d in ("", "3", "34") for e in ends] + [f"N734{d}{e}" for d in D for e in [""] + list(L + D)]
        self.assertEqual(len({ladd.n_number_hex(r) for r in regs}), len(regs))

    def test_not_a_us_registration(self):
        for reg in ("", "CGABC", "N0123", "N12I", "N123ABC", "NASA1", "AAL12"):
            self.assertEqual(ladd.n_number_hex(reg), "")


class Lists(Base):
    def test_who_is_listed(self):
        g = self.gate()
        for kw in ({"reg": LISTED}, {"callsign": LISTED}, {"hx": HX[LISTED]}, {"callsign": "xyz77 "}, {"reg": "C-GABC"},
                   {"callsign": "CGABC"}, {"hx": HX[FLAGGED]}, {"reg": FLAGGED}):
            self.assertTrue(g.listed(**kw), kw)
        for kw in ({}, {"reg": OTHER, "hx": HX[OTHER], "callsign": "AAL12"}):
            self.assertFalse(g.listed(**kw), kw)

    def test_when_faa_data_may_be_used(self):
        self.assertTrue(self.gate().open)
        self.write_list(LISTED, age_days=46)
        g = self.gate()
        self.assertFalse(g.open); self.assertIn("out of date", g.why)
        os.remove(self.path("list.txt"))
        self.assertTrue(self.gate(stats_path=self.path("new")).open)                         # never had one: community flags
        self.assertFalse(self.gate(stats_path=self.path("new"), required=True).open)
        self.assertFalse(self.gate(stats_path=self.path("new"), db_path=self.path("none")).open)

    def test_a_list_that_goes_missing_or_is_cut_short_turns_faa_data_off(self):
        g = self.gate(); g.close()
        os.remove(self.path("list.txt"))
        self.assertFalse(self.gate().open)                 # also after a restart
        g.refresh(self.t)
        self.assertFalse(g.open)
        self.write_list("<html>Please sign in</html>")
        g.refresh(self.t)
        self.assertFalse(g.open)
        self.write_list(LISTED)
        g.refresh(self.t)
        self.assertTrue(g.open)
        self.assertEqual([r["event"] for r in self.log() if "faa" in r["event"]][-2:], ["faa data off", "faa data on"])


class Door(Base):
    def receive(self, f, *flights):
        f.client._on_payload("sfdps", message(*flights))
        return set(f.store.by_call)

    def test_listed_flights_are_dropped_and_others_kept(self):
        f = self.fusion()
        self.assertEqual(self.receive(f, sfdps(LISTED), sfdps("EJA1", HX[LISTED]), sfdps("EJA2", reg=FLAGGED), sfdps("XYZ77"),
                                      sfdps("DAL1", HX[OTHER], "g1")), {"DAL1"})
        self.assertEqual((set(f.store.ident), set(f.store.hex_index)), ({"g1"}, {HX[OTHER]}))
        self.assertEqual((f.gate.checked, f.gate.dropped), (5, 4))

    def test_tfms(self):
        f = self.fusion()
        f.client._on_payload("tfms", f'<d><fltdMessage acid="{LISTED}" msgType="flightPlanInformation"/><fltdMessage acid="DAL1" msgType="x"/></d>')
        self.assertEqual(set(f.store.by_call), {"DAL1"})

    def test_a_message_with_only_the_call_sign_follows_one_that_named_the_aircraft(self):
        f = self.fusion()
        self.assertEqual(self.receive(f, sfdps("EJA1", gufi="g1")), {"EJA1"})                # nothing says whose it is yet
        self.assertEqual(self.receive(f, sfdps("EJA1", HX[LISTED], "g1")), set())            # what was kept goes too
        self.assertEqual((f.store.ident, f.store.hex_index), ({}, {}))
        self.assertEqual(self.receive(f, sfdps("EJA1")), set())
        self.t += ladd.CALL_KEEP_S + 1                                                       # the call sign is someone else's later
        f.gate.refresh(self.t)
        self.assertEqual(self.receive(f, sfdps("EJA1", HX[OTHER], "g2")), {"EJA1"})
        self.assertEqual(self.receive(f, sfdps("EJA9", gufi="g1")), {"EJA1"})                # but that flight never is

    def test_adsb_tells_whose_call_sign_it_is(self):
        f = self.fusion()
        self.receive(f, sfdps("EJA1"))
        self.assertTrue(f.gate.saw_adsb({"hex": HX[LISTED], "flight": "EJA1  "}, self.t))
        self.assertEqual(self.receive(f, sfdps("EJA1")), set())
        self.assertTrue(f.gate.saw_adsb({"hex": "abc999", "dbFlags": 8, "flight": "EJA3"}, self.t))       # adsb.lol's flag alone
        self.assertEqual(self.receive(f, sfdps("EJA3"), sfdps("EJA4", "abc999")), set())

    def test_what_faa_data_says_never_changes_who_is_listed(self):
        f = self.fusion()
        self.receive(f, sfdps("EJA1", HX[LISTED], "g1"), sfdps("DAL1", HX[OTHER], "g1"))
        self.assertFalse(f.gate.listed(HX[OTHER], OTHER, "EJA1"))
        self.assertFalse(f.gate.saw_adsb({"hex": HX[OTHER], "r": OTHER, "flight": "EJA1"}, self.t))

    def test_nothing_is_read_while_faa_data_is_off(self):
        self.write_list(LISTED, age_days=60)
        f = self.fusion()
        self.assertEqual(self.receive(f, sfdps("DAL1")), set())
        self.assertEqual((f.gate.unread, f.store.counts["parsed"]), (1, 0))

    def test_a_new_list_applies_to_what_is_already_there(self):
        f = self.fusion()
        self.receive(f, sfdps(OTHER, HX[OTHER], "g1"), sfdps("DAL1"))
        self.write_list(f"{LISTED} {OTHER}")
        f.gate.refresh(self.t)
        self.assertEqual((set(f.store.by_call), f.store.ident), ({"DAL1"}, {}))

    def test_saved_plans_and_samples_have_no_listed_aircraft(self):
        plan = lambda cs, hx, g: {"callsign": cs, "hex": hx, "gufi": g, "updated": 9e9, "dep": "KSFO"}
        with open(self.path("plans.json"), "w") as fh:     # as saved before this existed
            json.dump({"saved": 0, "version": 2, "plans": [plan("EJA1", HX[LISTED], "g1"), plan("DAL1", "", "g2")],
                       "ident": {"g1": [HX[LISTED], "", 9e9, "KSFO", "KJFK"], "g2": ["", "", 9e9, "KATL", "KLGA"],
                                 "g3": ["", "", 9e9, "KTEB", "KPBI"]}}, fh)
        f = self.fusion(samples_per_product=5)
        self.assertEqual((set(f.store.by_call), set(f.store.ident)), ({"DAL1"}, {"g2"}))
        with open(self.path("plans.json")) as fh:
            text = fh.read()
        for word in ("EJA1", HX[LISTED], "KTEB"):
            self.assertNotIn(word, text)
        self.receive(f, sfdps("DAL2"), sfdps(LISTED)); self.receive(f, sfdps("DAL3"))
        with open(self.path("samples/sfdps_0000.xml")) as fh:
            self.assertIn("DAL3", fh.read())
        self.assertEqual(os.listdir(self.path("samples")), ["sfdps_0000.xml"])


class Figures(Base):
    def test_different_aircraft_over_24_hours(self):
        c = ladd.DropCounter(NOW)
        for h in range(30):                                # 100 all day, and 50 others each hour
            for _ in range(2):
                for i in range(100):
                    c.add(f"all{i}", NOW + h * 3600)
                for i in range(50):
                    c.add(f"h{h}-{i}", NOW + h * 3600)
        self.assertAlmostEqual(c.total(NOW + 29 * 3600), 100 + 24 * 50, delta=6)
        self.assertEqual((len(c.filters), c.hours(NOW + 29 * 3600)), (24, 24.0))
        self.assertAlmostEqual(c.total(NOW + 52 * 3600), 150, delta=3)
        self.assertEqual(c.total(NOW + 99 * 3600), 0)

    def test_filters_are_noisy_and_differ(self):
        c = ladd.DropCounter(NOW)
        for h in range(2):
            c.add("a", NOW + h * 3600)
        (k1, b1), (k2, b2) = c.filters.values()
        self.assertNotEqual(k1, k2)
        for b in (b1, b2):
            self.assertAlmostEqual(int.from_bytes(b, "little").bit_count() / c.BITS, 0.25, delta=0.01)

    def test_files_name_no_aircraft(self):
        f = self.fusion()
        for m in (sfdps("EJA1", HX[LISTED], "g1"), sfdps("EJA1", gufi="g1"), sfdps(LISTED), sfdps("XYZ77", pos="")):
            f.client._on_payload("sfdps", message(m))
        self.t += 3600
        f.gate.housekeeping(self.t, search=f.store.listed_count)
        f.gate.close()
        hour = [r for r in self.log() if r["event"] == "hour"][0]
        self.assertEqual((hour["messages_checked"], hour["messages_dropped"], hour["found_on_faa_side"]), (4, 4, 0))
        with open(self.path("stats")) as fh:
            stats = json.load(fh)
        self.assertEqual(stats["dropped_24h"], 1)          # one aircraft under two names; XYZ77 only has a plan
        with open(self.path("log")) as a, open(self.path("stats")) as b:
            text = a.read() + b.read()
        for word in ("EJA1", LISTED, HX[LISTED], "XYZ77", "g1"):
            self.assertNotIn(word, text)
        self.assertIn("last 1 hours: 1 ", ladd.report(self.path("stats"), self.path("log"), now=self.t))


class InTheForecaster(Base):
    def setUp(self):
        super().setUp()
        self.f = self.fusion()
        self.fc = af.Forecaster(clock=lambda: self.t, swim=self.f, gate=self.f.gate)
        self.f.nav.add("KSFO", 40.0, -101.0); self.f.nav.add("KJFK", 40.0, -98.0)

    def radar(self, *flights):
        self.f.client._on_payload("sfdps", message(*flights))
        self.fc._strip_listed(); self.fc.merge_swim(self.t)

    def adsb(self, hx, flight, **kw):
        self.t += 20
        self.fc.ingest(self.fc.cands[0], {"now": self.t * 1000, "ac": [
            {"hex": hx, "flight": flight, "lat": 40.0, "lon": -100.0, "seen_pos": 0, "alt_baro": 34000, "gs": 400, "track": 90, **kw}]}, self.t)

    def test_faa_data_already_used_is_taken_back(self):
        self.radar(sfdps("EJA1", t="2026-12-26T00:00:00Z"))
        self.assertEqual({k: t.src for k, t in self.fc.tracks.items()}, {"~EJA1": "swim"})
        self.adsb("abc999", "EJA1")
        self.assertIsNotNone(self.fc.tracks["abc999"].route)
        self.adsb("abc999", "EJA1", dbFlags=8)             # only now known to be listed
        self.assertEqual((self.fc.tracks, set(self.fc.info.db)), ({}, set()))
        tr = self.fc.adsb_only.tracks["abc999"]
        self.assertEqual((tr.route, tr.dep, tr.arr, tr.src, tr.sel_alt == tr.sel_alt, len(tr.hist)), (None, "", "", "adsb", False, 1))
        self.assertEqual(self.fc.listed_with_faa_data(), 0)

    def test_listed_after_only_radar(self):
        self.radar(sfdps("EJA1"), sfdps("DAL1", pos="35 -90"))
        self.radar(sfdps("EJA1", HX[LISTED]))
        self.assertEqual(set(self.fc.tracks), {"~DAL1"})

    def test_faa_data_switched_off(self):
        self.radar(sfdps("DAL1"))
        self.adsb(HX[OTHER], "DAL1")
        os.utime(self.path("list.txt"), (0, 0))
        self.f.gate.refresh(self.t); self.fc._strip_listed()
        self.assertEqual([(t.route, t.dep) for t in self.fc.tracks.values()], [(None, "")])

    def test_linked_while_the_loop_is_busy(self):
        """FAA messages arrive on their own threads: one can name an aircraft between the sweep and the feed."""
        self.radar(sfdps("EJA1"))
        self.assertEqual([a["flight"] for a in self.fc.feed(self.t)["aircraft"]], ["EJA1"])       # nothing says it's listed
        self.f.client._on_payload("sfdps", message(sfdps("EJA1", HX[LISTED], "g1")))
        self.assertEqual(self.fc.feed(self.t)["aircraft"], [])
        self.assertEqual((self.fc.listed_with_faa_data(), self.f.gate.late), (0, 1))

    def test_another_address_with_a_listed_call_sign_gets_no_faa_data(self):
        self.f.client._on_payload("sfdps", message(sfdps("EJA1", HX[LISTED], "g1"), sfdps("EJA2", HX[OTHER], "g2")))
        self.adsb(HX[OTHER], "EJA1", r=OTHER)
        self.assertEqual([(a["flight"], a["fc"], a["dep"]) for a in self.fc.feed(self.t)["aircraft"]], [("EJA1", False, None)])
        self.assertEqual((self.fc.listed_with_faa_data(), self.f.gate.late), (0, 0))
        for _ in range(4):
            self.adsb(HX[OTHER], "EJA1", r=OTHER)
            self.fc.layers.update(self.t)
        self.assertEqual(self.fc.layers.links.by_hex, {})
        for _ in range(4):                                 # with a call sign of its own, it does
            self.adsb(HX[OTHER], "EJA2", r=OTHER)
            self.fc.layers.update(self.t)
        self.assertEqual(set(self.fc.layers.links.by_hex), {HX[OTHER]})
        self.f.gate.saw_adsb({"hex": HX[LISTED], "flight": "EJA2"}, self.t)
        self.fc.layers.update(self.t)
        self.assertEqual(self.fc.layers.links.by_hex, {})

    def test_a_call_sign_that_expired_is_new_again(self):
        self.f.gate.saw_adsb({"hex": HX[LISTED], "flight": "EJA1"}, self.t)
        self.t += ladd.CALL_KEEP_S + 5
        self.f.client._on_payload("sfdps", message(sfdps("EJA1")))
        self.assertEqual(set(self.f.store.by_call), {"EJA1"})
        self.f.gate.saw_adsb({"hex": HX[LISTED], "flight": "EJA1"}, self.t)
        self.assertEqual(self.f.store.by_call, {})

    # -- the two sides
    def ids(self):
        """public id -> ICAO address, on both sides"""
        return {s.anon.id(u): k for s in (self.fc, self.fc.adsb_only) for k, u in s.uids.items()}

    def fly(self, faa, show=True):
        """Ten minutes of a listed and an ordinary aircraft on ADS-B, with FAA data or without; returns both feeds."""
        self.setUp()
        self.fc.show_listed = show
        for k in range(10):
            if faa:
                flights = [sfdps(cs, hx, g, pos=f"40.1 {-100 + k * 0.1:.1f}", t=f"2026-12-26T00:0{k}:30Z") for cs, hx, g in (
                    ("EJA1", HX[LISTED], "g1"), ("EJA1", "", "g1"), ("EJA1", "", ""), (LISTED, "", ""), ("DAL1", HX[OTHER], "g2"))]
                self.radar(*flights)
            self.t += 40
            self.fc.ingest(self.fc.cands[0], {"now": self.t * 1000, "ac": [
                {"hex": hx, "flight": cs, "r": r, "lat": 40.0, "lon": -100.0 + k * 0.1, "seen_pos": 0, "alt_baro": 34000, "gs": 400, "track": 90}
                for hx, cs, r in ((HX[LISTED], "EJA1", LISTED), (HX[OTHER], "DAL1", OTHER))]}, self.t)
        return self.fc.feed(self.t)["aircraft"]

    def test_faa_data_makes_no_difference_to_listed_aircraft(self):
        """The clean room: everything known about them is the same to the last digit, with FAA data or without."""
        results = []
        for faa in (True, False):
            feed = self.fly(faa)
            feed = {self.ids()[a.pop("id")]: a for a in feed}
            feed = {"EJA1": feed[HX[LISTED]], "DAL1": feed[HX[OTHER]]}
            for a in feed.values():
                del a["hex"]                               # the id again: each run has its own salt
            side = self.fc.adsb_only
            side._learn([])
            results.append((repr(side.tracks), repr(side.info.db), json.dumps(side.err.to_json()), json.dumps(feed["EJA1"]),
                            json.dumps(side.snapshot(self.t))))
            self.assertEqual(feed["DAL1"]["fc"], faa)      # while the other one does get its FAA route
            self.assertEqual(feed["DAL1"]["dep"], "KSFO" if faa else None)
        self.assertEqual(*results)

    def test_each_aircraft_is_on_one_side_only(self):
        self.fly(True)
        self.assertEqual((set(self.fc.tracks), set(self.fc.adsb_only.tracks)), ({HX[OTHER]}, {HX[LISTED]}))
        self.assertEqual((set(self.fc.info.db), set(self.f.store.by_call)), ({HX[OTHER]}, {"DAL1"}))
        self.assertNotIn(HX[LISTED], json.dumps([self.fc.snapshot(self.t), self.fc.state()]))
        self.write_list("N9ZZ")                            # taken off the list again
        self.f.gate.refresh(self.t)
        self.adsb(HX[LISTED], "EJA1")
        self.assertEqual((set(self.fc.tracks), self.fc.adsb_only.tracks), ({HX[OTHER], HX[LISTED]}, {}))

    def test_listed_aircraft_are_published_only_when_switched_on(self):
        self.assertFalse(af.SHOW_LISTED)
        for show in (False, True):
            feed = self.fly(True, show)
            feed = {self.ids()[a["id"]]: a for a in feed}
            self.assertEqual(set(feed), {HX[OTHER]} | ({HX[LISTED]} if show else set()))
            doc = self.fc.public_doc(self.t, 0.0, self.fc.snapshot(self.t))
            self.assertEqual({self.ids()[a["id"]] for a in doc["aircraft"]}, set(feed))
            text = json.dumps([doc, list(feed.values())])
            for word in ("ladd", LISTED, OTHER, HX[LISTED], HX[OTHER], "EJA1"):
                self.assertNotIn(word, text)
        self.assertEqual((feed[HX[LISTED]]["fc"], feed[HX[LISTED]]["dep"], feed[HX[LISTED]]["p"][0][1]), (False, None, -99.1))

    def test_no_way_in_for_faa_data(self):
        with self.assertRaises(ValueError):
            self.fc.adsb_only.swim = self.f
        self.assertEqual((self.fc.adsb_only.swim, len(self.fc.adsb_only.runways.lat)), (None, 0))

    def test_saved_state_from_before(self):
        fix = {"t": self.t, "lat": 40, "lon": -100, "alt": 1, "gs": 1, "trk": 1}
        with open(self.path("pos"), "w") as fh:
            json.dump({"generated": self.t, "aircraft": [{"hex": HX[r], "reg": r, "flight": "X1", "fix": {"key": HX[r], **fix}}
                                                          for r in (LISTED, OTHER)]}, fh)
        self.fc.bootstrap(self.path("pos"))
        self.assertEqual(set(self.fc.tracks), {HX[OTHER]})
        self.assertEqual(self.fc.adsb_only.tracks, {})     # those fixes were next to FAA data: not used

    def test_count_history(self):
        self.fc.use_box, self.fc.demand_path, self.fc.box_every_s = True, "", 20
        ac = [{"hex": h, "lat": 40, "lon": -100, "seen_pos": 0, "alt_baro": 1000, "gs": 200, "track": 1} for h in HX.values()]
        self.fc.fetch_box = lambda: {"now": self.t * 1000, "ac": ac}
        self.t += 60; self.fc.step()
        ac.pop(0)
        self.t += 60; self.fc.step()
        self.assertEqual(list(self.f.gate.on_adsb.values()), [[3, 2, 2]])        # 2, then 1
        self.f.gate.close()
        self.assertEqual(self.gate().on_adsb, self.f.gate.on_adsb)
        self.assertEqual(self.fc.status_doc(self.t)["aircraft"]["tracked"], 3)
        self.assertRegex(ladd.report(self.path("stats"), self.path("log"), now=self.t), r"2026-12-26 00:00 +2 +2\n")


if __name__ == "__main__":
    unittest.main()
