"""ADSBItalia as a second ADS-B source: what it accepts, when it asks, the LADD split, and doing without it. No network."""
import email.message, io, os, sys, unittest, urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
import adsb_forecaster as af
import adsbitalia, feed_server, status
from circles import CIRCLES
from test_ladd import Base, FLAGGED, HX, LISTED, NOW, OTHER


def plane(hx, lat=33.6, lon=-84.4, **kw):
    return {"hex": hx, "lat": lat, "lon": lon, "alt_baro": 30000, "gs": 420.0, "track": 90.0, "seen_pos": 1.0, "flight": "DAL1", **kw}


def refused(code, **headers):
    h = email.message.Message()
    for k, v in headers.items():
        h[k.replace("_", "-")] = v
    return urllib.error.HTTPError("https://adsbitalia.it/", code, "no", h, io.BytesIO())


class Parse(unittest.TestCase):
    def test_both_list_names_and_clock_units(self):
        for key, now in (("ac", NOW * 1000), ("aircraft", NOW), ("ac", None)):
            d = adsbitalia.parse({key: [plane("ABC123")], "now": now}, NOW)
            self.assertEqual((d["now"], d["ac"][0]["hex"]), (NOW * 1000, "abc123"))

    def test_a_clock_ahead_of_ours_cannot_make_fixes_from_the_future(self):
        self.assertEqual(adsbitalia.parse({"ac": [], "now": NOW + 500}, NOW)["now"], NOW * 1000)

    def test_refuses_what_it_does_not_know(self):
        for doc in ([], {}, {"error": "x"}, {"ac": "x"}, {"ac": [{"icao": "abc123", "latitude": 1}]},
                    {"ac": [plane("abc123")], "now": NOW - 300}):
            with self.assertRaises(ValueError):
                adsbitalia.parse(doc, NOW)

    def test_bad_values_are_left_out(self):
        rows = [plane("a1", gs="fast", squawk=7700, dbFlags=1), plane("a2", lat=95), plane("a3", seen_pos=None), "x", {"hex": None}]
        a1, a2, a3 = adsbitalia.parse({"ac": rows}, NOW)["ac"]
        self.assertFalse({"gs", "squawk", "dbFlags"} & set(a1))
        self.assertEqual([adsbitalia.usable(a) for a in (a1, a2, a3)], [True, False, False])


class Env(unittest.TestCase):
    def source(self, **env):
        with mock.patch.dict(os.environ, env, clear=True):
            return adsbitalia.from_env(lambda: NOW)

    def test_off_unless_switched_on_with_a_key(self):
        self.assertIsNone(self.source())
        self.assertIsNone(self.source(ADSBITALIA_API_KEY="k"))
        self.assertIsNone(self.source(ADSBITALIA="1"))
        self.assertIsNone(self.source(ADSBITALIA="1", ADSBITALIA_API_KEY="a\nb"))
        self.assertEqual(self.source(ADSBITALIA="1", ADSBITALIA_API_KEY="k").interval, 10)
        self.assertEqual(self.source(ADSBITALIA="1", ADSBITALIA_API_KEY="k", ADSBITALIA_INTERVAL_S="0").interval, 1)


class WithForecaster(Base):
    def setUp(self):
        super().setUp()
        self.asked, self.lol = [], []
        self.reply = lambda: {"now": self.t * 1000, "ac": [plane(HX[OTHER]), plane(HX[LISTED], flight=LISTED), plane(HX[FLAGGED], flight="")]}
        self.src = adsbitalia.Source(self.get, 10, lambda: self.t, run=lambda job: job())
        self.fc = af.Forecaster(clock=lambda: self.t, fetch_box=self.box, gate=self.gate(), italia=self.src)
        self.fc.demand_path = "x"
        self.fc.demand = {"C18": 1.0, "C12": 1.0}
        self.fc.refresh_demand = lambda now: None

    def get(self, lat, lon):
        self.asked.append((self.t, (lat, lon)))
        r = self.reply()
        if isinstance(r, Exception):
            raise r
        return r

    def box(self):
        self.lol.append(self.t)
        return {"now": self.t * 1000, "ac": [plane("abc001", 40.0, -100.0)]}

    def run_for(self, s):
        end = self.t + s
        while self.t < end:
            self.fc.step(); self.t += 1

    def test_asks_only_about_viewed_circles_in_turn_at_the_set_rate(self):
        self.run_for(61)
        self.assertEqual([c for _, c in self.asked[:4]], [CIRCLES[k] for k in ("C12", "C18", "C12", "C18")])
        self.assertTrue(all(b - a >= 10 for (a, _), (b, _) in zip(self.asked, self.asked[1:])))
        self.assertGreater(self.asked[0][0], NOW)          # not at once after a restart
        n, self.fc.demand = len(self.asked), {}
        self.run_for(60)
        self.assertEqual(len(self.asked), n)

    def test_its_aircraft_are_tracked_and_listed_ones_stay_on_their_own_side(self):
        self.run_for(15)
        self.assertEqual(self.fc.tracks[HX[OTHER]].src, "adsb")
        self.assertEqual(set(self.fc.adsb_only.tracks), {HX[LISTED], HX[FLAGGED]})
        self.assertFalse({HX[LISTED], HX[FLAGGED]} & (set(self.fc.tracks) | set(self.fc.layers.adsb.fixes) | set(self.fc.info.db)))
        self.assertNotIn(HX[LISTED], str(self.fc.feed_data(self.t)[0]))

    def test_adsb_lol_flags_outlast_an_answer_without_them(self):
        self.assertTrue(self.fc.gate.saw_adsb({"hex": HX[OTHER], "dbFlags": 8}, self.t))
        self.run_for(15)
        self.assertNotIn(HX[OTHER], self.fc.tracks)

    def test_adsb_lol_carries_on_the_same_without_it(self):
        self.run_for(600)
        for reply in (refused(500), refused(403), OSError("gone"), {"nonsense": 1}):
            self.setUp()
            self.reply = lambda: reply
            self.run_for(600)
            failing, asked = self.lol, len(self.asked)
            self.assertLessEqual(asked, 5)
            self.setUp(); self.fc.italia = None
            self.run_for(600)
            self.assertEqual(failing, self.lol)
            self.assertGreater(len(failing), 2)

    def test_waits_after_a_refusal_and_recovers(self):
        good, self.reply = self.reply, lambda: refused(429, Retry_After="600")
        self.run_for(300)
        self.assertEqual(len(self.asked), 1)
        self.reply = good
        self.run_for(400)
        self.assertGreater(len(self.asked), 2)
        self.assertEqual(self.src.status(self.t)["failed"], 1)

    def test_an_answer_that_breaks_ingest_does_not_stop_the_loop(self):
        with mock.patch.object(self.fc, "ingest", side_effect=RuntimeError("x")), self.assertLogs(level="ERROR"):
            self.fc.box_off_until = self.t + 1000
            self.fc.budget.used = self.fc.budget.limit
            self.run_for(15)

    def test_credit_and_status_only_while_it_is_on(self):
        self.run_for(15)
        for on in (True, False):
            if not on:
                self.fc.italia = None
            for text in (self.fc.feed_data(self.t)[0]["attribution"], self.fc.public_doc(self.t, 0, [])["attribution"], self.fc.credit()):
                self.assertIn("adsb.lol (ODbL)", text)
                self.assertEqual("ADSBItalia (adsbitalia.it" in text, on)
            page = status.render(status.status_doc({**self.fc.status_doc(self.t), "age_s": 1}, None, 0, None, self.t))
            self.assertEqual("ADSBItalia queries" in str(page), on)

    def test_added_counts_only_what_adsb_lol_lacks_and_never_listed_aircraft(self):
        rows = [plane(HX[OTHER]), plane("abc001", 40.0, -100.0), plane("abc002", 54.0, -100.0), plane(HX[LISTED], flight=LISTED)]
        self.reply = lambda: {"now": self.t * 1000, "ac": rows}
        self.run_for(15)
        self.assertEqual(self.fc.status_doc(self.t)["adsbitalia"]["added"], 1)     # not adsb.lol's, not the one north of the area, not the listed one
        page = str(status.render(status.status_doc({**self.fc.status_doc(self.t), "age_s": 1}, None, 0, None, self.t)))
        self.assertIn("Added by ADSBItalia", page)
        self.fc.box_seen.add(HX[OTHER])
        self.assertEqual(self.fc.italia_added(self.t), 0)
        self.fc.box_seen.clear()
        self.assertEqual(self.fc.italia_added(self.t + 400), 0)
        self.assertEqual(self.fc.italia_fix, {})
        self.fc.box_off_until = self.t + 1000
        self.assertIsNone(self.fc.italia_added(self.t))

    def test_credit_in_the_traffic_layers(self):
        self.run_for(15)
        path = self.path("layers.npz")
        self.fc.layers.write(path, self.t)
        cls = next(c for c in vars(feed_server).values() if isinstance(c, type) and hasattr(c, "ROUTES_KEPT_S"))
        body = cls(path); body.refresh()
        text = body.body(None, self.t).decode()
        self.assertIn('"adsb": "Contains data from adsb.lol (ODbL) and ADSBItalia', text)
        self.assertNotIn("adsb_credit", text)


if __name__ == "__main__":
    unittest.main()
