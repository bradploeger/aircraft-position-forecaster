"""?lead= on the aircraft endpoints: which aircraft are listed, and where. No network."""
import json, os, sys, tempfile, time, unittest

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import adsb_forecaster as af
import feed_server

LEADS = list(af.FEED_LEADS)
EVERYWHERE = lambda la, lo: np.ones(len(la), bool)


class Lead(unittest.TestCase):
    def answer(self, lead, aircraft, feed_age=2.0, path_max=af.PATH_MAX_S, leads=LEADS):
        """aircraft: {flight: (forecast?, age of the last report, seconds to landing)}. Forecasts fly north at 1 degree per 1000 s."""
        n, L = len(aircraft), len(leads)
        fc, age, arrive = (np.array(x) for x in zip(*aircraft.values()))
        P, S = np.zeros((n, L, 3)), np.zeros((n, L))
        P[:, :, 0] = 40 + np.where(fc[:, None], np.array(leads) / 1000.0, 0)
        P[:, :, 1] = -90
        head = {"anonymous": True, "generated": time.time() - feed_age, "leads": leads, "max_stale": af.MAX_STALE_S, "path_max": path_max,
                "observed_max": 21.0, "aircraft": [{"id": f, "flight": f, "phase": "cruise", "route": True} for f in aircraft]}
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "feed.npz")
            np.savez(p, head=np.frombuffer(json.dumps(head).encode(), np.uint8), P=P, S=S, age=age.astype(float), gs=np.zeros(n),
                     track=np.zeros(n), vr=np.zeros(n), ground=np.zeros(n, bool), fc=fc.astype(bool), arrive=arrive.astype(float))
            feed = feed_server.Feed(p)
            feed.refresh()
            return {a["flight"]: a for a in feed_server.build(feed, EVERYWHERE, float(lead), False)["ac"]}

    def test_observed_stay_where_they_were(self):
        for lead in (0, 30, 900):
            a = self.answer(lead, {"OBS": (False, 5, np.inf)})["OBS"]
            self.assertEqual((a["lat"], a["lon"]), (40, -90))
            self.assertAlmostEqual(a["seen_pos"], 7, delta=0.5)        # its age now, not at now + lead

    def test_observed_still_drop_out_when_old(self):
        for lead in (0, 900):
            self.assertEqual(self.answer(lead, {"OBS": (False, 20, np.inf)}), {})

    def test_forecasts_up_to_the_maximum(self):
        for lead in (0, 600, 895, 900):
            a = self.answer(lead, {"NEW": (True, 5, np.inf), "OLD": (True, 600, np.inf)})
            self.assertEqual(set(a), {"NEW", "OLD"})
            self.assertAlmostEqual(a["NEW"]["lat"], 40 + (lead + 2) / 1000, delta=0.001)

    def test_last_report_too_old_now(self):
        for lead in (0, 900):
            self.assertEqual(self.answer(lead, {"OLD": (True, 899, np.inf)}), {})

    def test_landed_by_then(self):
        plane = {"LANDS": (True, 5, 300)}
        self.assertIn("LANDS", self.answer(200, plane))
        self.assertEqual(self.answer(300 + feed_server.ARRIVED_GRACE_S + 60, plane), {})

    def test_never_past_the_end_of_the_forecast(self):
        """A feed without the 30-minute paths keeps the old limit, rather than freezing aircraft at the last point."""
        short = dict(path_max=0, leads=[x for x in LEADS if x <= 900])
        plane = {"A": (True, 5, np.inf)}
        self.assertIn("A", self.answer(800, plane, **short))
        self.assertEqual(self.answer(900, plane, **short), {})


if __name__ == "__main__":
    unittest.main()
