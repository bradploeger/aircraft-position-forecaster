"""The forecaster's whole-country box query: its timing, falling back to circles, and what it learns. No network."""
import io, os, sys, unittest, urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import adsb_forecaster as af


class Clock:
    def __init__(self, t=1_798_300_800.0):          # midnight UTC, so the day's quota is all there
        self.t = t

    def __call__(self):
        return self.t


def answer(now, planes):
    return {"now": now * 1000, "total": len(planes), "msg": "No error",
            "ac": [{"hex": h, "lat": la, "lon": lo, "alt_baro": 35000, "gs": 450.0, "track": 90.0, "seen_pos": 0.5}
                   for h, la, lo in planes]}


class BoxPoll(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.box_calls, self.circle_calls = [], []
        self.box_reply = lambda: answer(self.clock(), [("a1", 40.6, -73.8), ("a2", 34.0, -118.2), ("a3", 47.4, -122.3)])
        self.fc = af.Forecaster(clock=self.clock, fetch=self.circle, fetch_box=self.box)
        self.fc.demand_path = ""                     # as if someone were always looking
        self.fc.budget.limit = 1000
        self.fc.access = self.fc.access[:1]
        self.fc.api = self.fc.access[0]

    def box(self):
        self.box_calls.append(self.clock())
        r = self.box_reply()
        if isinstance(r, Exception):
            raise r
        return r

    def circle(self, lat, lon):
        self.circle_calls.append(self.clock())
        return answer(self.clock(), [])

    def run_for(self, seconds, tick=1.0):
        end = self.clock.t + seconds
        while self.clock.t < end:
            self.fc.step()
            self.clock.t += tick

    def test_one_query_every_87_seconds_with_1000_a_day(self):
        self.assertEqual(self.fc.box_interval(), 87.0)
        self.run_for(3600)
        self.assertEqual(len(self.box_calls), 42)            # 3,600 / 87, plus the first one at once
        self.assertEqual({b - a for a, b in zip(self.box_calls, self.box_calls[1:])}, {87.0})
        self.assertEqual(self.circle_calls, [])

    def test_a_whole_day_stays_within_the_quota(self):
        self.run_for(86400, tick=3.0)
        self.assertLessEqual(len(self.box_calls), 1000)
        self.assertGreater(len(self.box_calls), 950)

    def test_interval_follows_the_key_in_use(self):
        self.fc.budget.limit = 500
        self.assertEqual(self.fc.box_interval(), 173.0)
        self.fc.box_every_s = 60
        self.assertEqual(self.fc.box_interval(), 60.0)

    def test_tracks_and_circles_learn_from_it(self):
        self.fc.step()
        self.assertEqual(set(self.fc.tracks), {"a1", "a2", "a3"})
        for c in self.fc.cands:
            self.assertEqual(c.last_t, self.clock())
        self.assertTrue(any(c.expected >= 1 for c in self.fc.cands))

    def test_nobody_looking_means_no_query(self):
        self.fc.demand_path = os.path.join(os.path.dirname(__file__), "no-such-demand.json")
        self.run_for(600)
        self.assertEqual(self.box_calls, [])

    def test_falls_back_to_circles_for_an_hour_when_the_box_is_refused(self):
        self.box_reply = lambda: urllib.error.HTTPError("u", 404, "Not Found", {}, io.BytesIO())
        self.fc.step()
        self.assertEqual(len(self.box_calls), 1)
        self.assertFalse(self.fc.box_mode(self.clock()))
        for c in self.fc.cands:                              # pretend demand weighting picked them all
            c.last_attempt = -1e9
        self.run_for(120)
        self.assertGreater(len(self.circle_calls), 0)
        self.assertEqual(len(self.box_calls), 1)
        self.clock.t += af.BOX_RETRY_S
        self.box_reply = lambda: answer(self.clock(), [])
        self.fc.step()
        self.assertEqual(len(self.box_calls), 2)
        self.assertTrue(self.fc.box_mode(self.clock()))

    def test_an_answer_without_aircraft_list_counts_as_refused(self):
        self.box_reply = lambda: {"now": 0, "msg": "something else"}
        self.fc.step()
        self.assertFalse(self.fc.box_mode(self.clock()))

    def test_a_429_backs_off_but_keeps_the_box(self):
        self.box_reply = lambda: urllib.error.HTTPError("u", 429, "Too Many", {}, io.BytesIO())
        self.fc.step()
        self.assertTrue(self.fc.box_mode(self.clock()))
        self.assertGreater(self.fc.rate.pause_until, self.clock())

    def test_no_box_polls_circles(self):
        self.fc.use_box = False
        self.run_for(60)
        self.assertEqual(self.box_calls, [])
        self.assertGreater(len(self.circle_calls), 0)


if __name__ == "__main__":
    unittest.main()
