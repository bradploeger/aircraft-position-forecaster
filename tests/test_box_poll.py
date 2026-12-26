"""The forecaster's whole-country box query: its timing, falling back to circles, and what it learns. No network."""
import io, os, sys, unittest, urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import adsb_forecaster as af


class Clock:
    def __init__(self, t=1_798_243_200.0):          # midnight UTC, so the day's quota is all there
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

    def test_flat_traffic_means_one_query_every_86_seconds(self):
        self.fc.traffic.w = [1.0] * 24
        self.assertAlmostEqual(self.fc.box_interval(self.clock()), 86.4)
        self.fc.traffic.learn = lambda t, n: None
        self.run_for(3600, tick=0.2)
        gaps = [b - a for a, b in zip(self.box_calls, self.box_calls[1:])]
        self.assertTrue(all(86 <= g <= 87 for g in gaps), gaps)
        self.assertEqual(self.circle_calls, [])

    def test_busy_hours_get_more_queries_and_the_day_stays_within_the_quota(self):
        self.fc.traffic.learn = lambda t, n: None        # keep the starting curve: these answers are tiny
        per_hour = [0] * 24
        self.run_for(86400, tick=2.0)
        for t in self.box_calls:
            per_hour[int(t % 86400 // 3600)] += 1
        self.assertLessEqual(len(self.box_calls), 1000)
        self.assertGreaterEqual(len(self.box_calls), 990)
        self.assertGreaterEqual(per_hour[18], 55)          # afternoon Eastern: about 1 a minute
        self.assertLessEqual(per_hour[10], 12)             # 5 am Eastern: about 1 every 7 minutes
        self.assertGreater(per_hour[18] / per_hour[10], 4)

    def test_queries_not_sent_speed_up_the_rest_of_the_day(self):
        self.fc.traffic.w = [1.0] * 24
        noon = self.clock() + 43200
        self.assertAlmostEqual(self.fc.box_interval(noon), 43.2)     # all 1,000 still left for half a day
        self.fc.budget.used = 500
        self.assertAlmostEqual(self.fc.box_interval(noon), 86.4)
        self.fc.budget.used = 1000
        self.assertEqual(self.fc.box_interval(noon), 43200)          # none left: wait for the new day
        self.fc.budget.used = 0
        self.assertEqual(self.fc.box_interval(noon + 43199), af.BOX_MIN_S)

    def test_traffic_curve_learns_and_is_saved(self):
        c = af.TrafficCurve()
        t = self.clock() + 18.5 * 3600                     # the middle of 18 UTC
        c.learn(t, 7200)
        self.assertAlmostEqual(c.at(t), 7200)              # first answer scales the whole guess
        self.assertAlmostEqual(c.at(t - 8 * 3600), 7200 / 6.0 * 0.9)
        c.learn(t, 8200)
        self.assertAlmostEqual(c.at(t), 7210)
        d = af.TrafficCurve(); d.from_json(c.to_json())
        self.assertTrue(d.calibrated)
        self.assertAlmostEqual(d.at(t), 7210)
        d.from_json({"w": [1, 2]})                         # nonsense is ignored
        self.assertAlmostEqual(d.at(t), 7210)

    def test_fixed_spacing_by_hand(self):
        self.fc.box_every_s = 60
        self.assertEqual(self.fc.box_interval(self.clock()), 60.0)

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
