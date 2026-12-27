"""Procedures in routes, easing onto a route, and routes sent over ACARS. No network."""
import csv, math, os, sys, tempfile, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import numpy as np
import acars, swim_ingest
import adsb_forecaster as af


def nav():
    d = tempfile.mkdtemp()
    fixes = "KAAA 30 -100,KBBB 30 -90,ENTRY 30 -95,TWO 30.2 -94,GATE 30.4 -93,LEFT 30.5 -92,RIGHT 29.5 -92,CLIMB 30.1 -99,EXIT 30.3 -98"
    with open(os.path.join(d, "fixes.csv"), "w") as f:
        f.write("ident,lat,lon\n" + "\n".join(x.replace(" ", ",") for x in fixes.split(",")))
    cols = ["ROUTE_PORTION_TYPE", "ROUTE_NAME", "BODY_SEQ", "POINT_SEQ", "POINT", "ARPT_RWY_ASSOC"]
    for fn, code, rows in (("STAR_RTE.csv", "STAR_COMPUTER_CODE", [
            ("GATE.ARRIV2", "TRANSITION", "ENTRY", ["ENTRY", "TWO", "GATE"], ""), ("GATE.ARRIV2", "BODY", "L", ["GATE", "LEFT"], "BBB/09"),
            ("GATE.ARRIV2", "BODY", "R", ["GATE", "RIGHT"], "BBB/27, CCC")]),
            ("DP_RTE.csv", "DP_COMPUTER_CODE", [("LEAVE1.CLIMB", "BODY", "A", ["CLIMB"], "AAA/18"), ("LEAVE1.CLIMB", "TRANSITION", "E", ["CLIMB", "EXIT"], "")])):
        with open(os.path.join(d, fn), "w", newline="") as f:
            w = csv.writer(f); w.writerow([code] + cols)
            for c, kind, name, pts, where in rows:
                for i, p in enumerate(pts):
                    w.writerow([c, kind, name, 1, i * 10, p, where])
    return swim_ingest.NavData().load_dir(d)


class Procedures(unittest.TestCase):
    def names(self, route, **kw):
        return [p[2] for p in swim_ingest.expand_route(route, self.nav, "KAAA", "KBBB", **kw)]

    def setUp(self):
        self.nav = nav()

    def test_arrival_and_departure_are_filled_in(self):
        self.assertEqual(self.names("KAAA.LEAVE1.EXIT..ENTRY.ARRIV2.KBBB"), ["KAAA", "CLIMB", "EXIT", "ENTRY", "TWO", "GATE", "KBBB"])
        self.assertEqual(self.names("ENTRY.ARRIV2", arr_rwy="27"), ["KAAA", "ENTRY", "TWO", "GATE", "RIGHT", "KBBB"])

    def test_joined_part_way_and_an_older_number(self):
        self.assertEqual(self.names("TWO.ARRIV1"), ["KAAA", "TWO", "GATE", "KBBB"])

    def test_unknown_procedure_is_skipped_as_before(self):
        self.assertEqual(self.names("ENTRY.NOSUC3"), ["KAAA", "ENTRY", "KBBB"])


class Easing(unittest.TestCase):
    def test_starts_on_its_own_track_and_ends_on_the_route(self):
        tr = af.Track("a", 0.0, 40.0, -100.0, 35000, 480.0, 60.0)
        tr.route = swim_ingest.RoutePath(np.array([40.0, 40.0]), np.array([-100.0, -90.0]), np.array([0.0, 460.0]), "on_route")
        fc = af.Forecaster(runways=af.Runways(None))
        h = np.array([15.0, 60.0, 900.0])
        lat, lon, _ = fc.report_leads([tr], 0.0, h)
        sl, so, _ = af.destination(40.0, -100.0, 60.0, 480 * h / 3600)
        off = af.haversine_nm(lat[0], lon[0], sl, so)
        self.assertLess(off[0], 0.02); self.assertLess(off[1], 0.5)
        rl, ro = swim_ingest.along_many([tr.route], (480 * h / 3600)[None, :])
        self.assertLess(af.haversine_nm(lat[0], lon[0], rl[0], ro[0])[2], 0.1)
        one = fc.report_predict([tr], [60.0])                  # one time at a time gives the same answer
        self.assertAlmostEqual(float(one[0][0]), float(lat[0][1]), places=6)


class Acars(unittest.TestCase):
    def test_route_with_procedures_and_runway(self):
        r = acars.parse_fpn("FPN/FNABC12/RP:DA:KDCA:AA:KMIA:CR:KDCAKMIA(09O):D:REBLL5.OTTTO:F:OTTTO,N38513W078123.Q176.CAROL:A:FROGZ5.DOWRY:F:LLEGG:AP:ILS 09.LLEGG:F:VKZ1A69")
        self.assertEqual((r["dep"], r["arr"], r["runway"], r["route"]), ("KDCA", "KMIA", "09", "REBLL5.OTTTO.Q176.CAROL..DOWRY.FROGZ5"))
        self.assertAlmostEqual(r["points"]["OTTTO"][0], 38 + 51.3 / 60); self.assertAlmostEqual(r["points"]["OTTTO"][1], -(78 + 12.3 / 60))

    def test_no_route(self):
        self.assertIsNone(acars.parse_fpn("FPN/RP:DA:KDCA")); self.assertIsNone(acars.read_message({"timestamp": 1, "text": "POSN"}))

    def test_who_sent_it(self):
        m = {"vdl2": {"t": {"sec": 5}, "avlc": {"src": {"addr": "11901A", "type": "Ground station"}, "dst": {"addr": "A1B2C3", "type": "Aircraft"},
                                                "acars": {"reg": ".N301-DN", "msg_text": "FPN/RP:DA:KA\r\nAA:F:"}}}}
        self.assertEqual(acars.read_message(m)[:3], (5.0, "a1b2c3", "N301DN"))


if __name__ == "__main__":
    unittest.main()
