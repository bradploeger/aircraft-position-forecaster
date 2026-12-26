"""Demand: every traffic request counts the same, with or without a location. No network."""
import json, os, sys, tempfile, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import circles, feed_server


class Demand(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "demand.json")
        self.t = 1_798_305_240.0
        self.rec = circles.DemandRecorder(self.path, clock=lambda: self.t)
        self.h = feed_server.Handler.__new__(feed_server.Handler)
        self.h.demand = self.rec

    def tearDown(self):
        self.dir.cleanup()

    def weights(self):
        self.rec.flush(force=True)
        return circles.read_demand(self.path, self.t)

    def test_a_request_with_a_location_counts_for_its_circle(self):
        self.h._wanted(40.6, -73.8)
        w = self.weights()
        self.assertEqual(list(w), [circles.circle_for(40.6, -73.8)])
        self.assertAlmostEqual(sum(w.values()), 1.0)

    def test_a_request_without_one_counts_the_same_spread_over_every_circle(self):
        self.h._wanted_anywhere()
        w = self.weights()
        self.assertEqual(set(w), set(circles.CIRCLES))
        self.assertAlmostEqual(sum(w.values()), 1.0, delta=0.02)    # the file rounds each weight to 3 places
        self.assertEqual(len(set(round(v, 9) for v in w.values())), 1)

    def test_no_header_needed(self):
        self.assertFalse(hasattr(feed_server, "check_auth"))
        self.assertFalse(hasattr(feed_server.Handler, "auth"))

    def test_the_forecaster_sees_any_request_as_someone_looking(self):
        self.h._wanted_anywhere()
        self.assertTrue(self.weights())                     # non-empty: adsb_forecaster.py polls

    def test_routes_for_all_and_lookups_record_demand(self):
        src = open(feed_server.__file__).read()
        i = src.index('elif kind == "all":')
        self.assertIn("self._wanted_anywhere()", src[i:i + 120])
        j = src.index("vals = [v.strip().upper()")
        self.assertIn("self._wanted_anywhere()", src[j - 80:j])


if __name__ == "__main__":
    unittest.main()
