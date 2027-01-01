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
        self.run_for(3600)
        gaps = [b - a for a, b in zip(self.box_calls, self.box_calls[1:])]
        self.assertTrue(self.fc.traffic.calibrated)             # learned that 3 aircraft age between answers
        self.assertAlmostEqual(self.fc.traffic.at(self.clock()), 3, delta=0.2)
        self.assertTrue(all(84 <= g <= 90 for g in gaps[1:]), gaps)
        self.assertEqual(self.circle_calls, [])

    def test_queries_follow_the_square_root_of_traffic_and_the_day_stays_within_the_quota(self):
        prior = af.TrafficCurve()
        self.fc.traffic.w = [2 * v for v in af.TRAFFIC_PRIOR]   # already learned: 2 aircraft per unit of the guess
        self.fc.traffic.calibrated = True
        def reply():
            n = max(1, round(2 * prior.at(self.clock())))
            return answer(self.clock(), [(f"a{k}", 30 + k * 0.5, -100.0) for k in range(n)])
        self.box_reply = reply
        per_hour = [0] * 24
        self.run_for(86400, tick=2.0)
        for t in self.box_calls:
            per_hour[int(t % 86400 // 3600)] += 1
        self.assertLessEqual(len(self.box_calls), 1000)
        self.assertGreaterEqual(len(self.box_calls), 985)
        ratio = per_hour[18] / per_hour[10]                    # 6.0 / 0.9 times the traffic
        self.assertAlmostEqual(ratio, (6.0 / 0.9) ** 0.5, delta=0.5)

    def test_queries_not_sent_speed_up_the_rest_of_the_day(self):
        self.fc.traffic.w = [1.0] * 24
        noon = self.clock() + 43200
        self.assertAlmostEqual(self.fc.box_interval(noon), 43.2, delta=0.1)     # all 1,000 still left for half a day
        self.fc.budget.used = 500
        self.assertAlmostEqual(self.fc.box_interval(noon), 86.4, delta=0.3)
        self.fc.budget.used = 1000
        self.assertEqual(self.fc.box_interval(noon), 43200)          # none left: wait for the new day
        self.fc.budget.used = 0
        self.assertEqual(self.fc.box_interval(noon + 43199), af.BOX_MIN_S)

    def test_a_radar_fix_counts_as_an_older_adsb_fix(self):
        self.fc.step()                                          # a1, a2, a3 seen by ADS-B just now
        self.clock.t += 10
        self.assertAlmostEqual(self.fc.age_sum_now(self.clock()), 3 * 10.5)
        self.fc.tracks["a1"].src, self.fc.tracks["a1"].t = "swim", self.clock() - 2   # a1: radar fix 2 s ago
        self.assertAlmostEqual(self.fc.age_sum_now(self.clock()), 2 * 10.5 + 2 + af.SWIM_PREFER_S)

    def test_the_next_query_waits_for_enough_age(self):
        self.fc.traffic.w = [3.0] * 24
        self.fc.traffic.calibrated = True
        self.fc.step()
        th = self.fc.age_threshold(self.clock())
        self.run_for(af.BOX_MIN_S + 1)
        self.assertEqual(len(self.box_calls), 1)
        while len(self.box_calls) == 1:
            self.fc.step(); self.clock.t += 1
        gap = self.box_calls[1] - self.box_calls[0]
        self.assertAlmostEqual(gap, (2 * th / 3) ** 0.5, delta=2)       # 3 aircraft: 3 d^2 / 2 = threshold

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

    def test_observed_aircraft_kept_until_the_next_query_should_have_refreshed_them(self):
        self.fc.box_every_s = 300
        self.fc.blocked = lambda rec: False                     # the test aircraft have no callsign to clear the LADD check
        self.fc.step()                                          # a1, a2, a3 seen just now, without FAA data
        t0 = self.clock()
        self.assertAlmostEqual(self.fc.observed_max_s(t0), 315.0)  # 105% of the 5-minute gap, not 2 minutes
        self.clock.t = t0 + 200
        head, _, _ = self.fc.feed_data(self.clock())
        self.assertEqual(head["observed_max"], 315.0)
        self.assertEqual({a["id"] for a in head["aircraft"]}, {self.fc.anon.id(self.fc.uids[h]) for h in ("a1", "a2", "a3")})
        self.clock.t = t0 + 400                                 # the next query is late: kept a little past it
        self.assertAlmostEqual(self.fc.observed_max_s(self.clock()), 420.0)
        self.fc.use_box = False                                 # circles: the fixed 2 minutes
        self.assertEqual(self.fc.observed_max_s(self.clock()), af.OBSERVED_MAX_S)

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

    def test_one_request_covers_the_strips_past_the_borders(self):
        urls = []
        fc = af.Forecaster(clock=self.clock)
        fc._get = lambda url, timeout: urls.append(url) or answer(self.clock(), [])
        fc.fetch_box()
        self.assertEqual(urls, ["https://api.adsb.lol/re-api/?box=22.5,52.5,-129.5,-62.5&jv2"])

    def test_aircraft_past_the_borders_are_public_without_their_registrations(self):
        r = answer(self.clock(), [("c01234", 51.05, -114.07), ("0d1234", 25.69, -100.32)])       # Calgary, Monterrey
        r["ac"][0].update(r="C-FABC", flight="CFABC"); r["ac"][1].update(r="XA-ABC", flight="XAABC")
        self.box_reply = lambda: r
        self.fc.step()
        self.assertEqual(set(self.fc.tracks), {"c01234", "0d1234"})
        now = self.clock()
        doc = self.fc.public_doc(now, 0.0, self.fc.snapshot(now, 0.0))
        self.assertEqual(len(doc["aircraft"]), 2)
        for word in ("FABC", "AABC", "c01234", "0d1234"):
            self.assertNotIn(word, str(doc))

    def test_no_box_polls_circles(self):
        self.fc.use_box = False
        self.run_for(60)
        self.assertEqual(self.box_calls, [])
        self.assertGreater(len(self.circle_calls), 0)


if __name__ == "__main__":
    unittest.main()
