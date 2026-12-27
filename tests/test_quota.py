"""The daily quota: all but one request used, the last at 23:59:55 UTC, never two within 20 s. No network."""
import io, json, os, sys, tempfile, unittest, urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import adsb_forecaster as af

MIDNIGHT = 1_798_243_200.0
LAST = MIDNIGHT + 86395                          # 23:59:55
NOBODY = os.path.join(os.path.dirname(__file__), "no-such-demand.json")


class Quota(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.log = os.path.join(self.dir.name, "last_request.json")
        self.t, self.sent = MIDNIGHT, []
        self.fail = lambda n: None               # request number -> exception to raise, or None
        self.fc = self.forecaster()

    def forecaster(self, limit=1000):
        fc = af.Forecaster(clock=lambda: self.t, fetch=lambda *_: self.reply(), fetch_box=self.reply)
        fc.budget.limit, fc.demand_path = limit, ""
        return fc

    def reply(self):
        self.sent.append(self.t)
        e = self.fail(len(self.sent))
        if e:
            raise e
        n = max(1, round(3 * af.TrafficCurve().at(self.t)))
        return {"now": self.t * 1000, "ac": [{"hex": f"a{k}", "lat": 30 + k * 0.5, "lon": -100.0, "alt_baro": 35000,
                                              "gs": 450.0, "track": 90.0, "seen_pos": 0.5} for k in range(n)]}

    def run_until(self, end):
        """Like Forecaster._loop: wakes as it would."""
        nxt = self.t
        while self.t < end:
            self.fc.step()
            nxt = max(nxt + self.fc.next_wait(), self.t)
            if self.t < (d := self.fc.next_deadline(self.t)) < nxt:
                nxt = d
            self.t = nxt

    def check_gaps(self):
        gaps = [b - a for a, b in zip(self.sent, self.sent[1:])]
        self.assertGreaterEqual(min(gaps), af.MIN_GAP_S)
        return gaps

    def test_number_999_of_1000_goes_out_at_23_59_55(self):
        self.run_until(MIDNIGHT + 86400)
        self.assertEqual(len(self.sent), 999)
        self.assertAlmostEqual(self.sent[-1], LAST, delta=0.01)
        self.assertLess(max(self.check_gaps()), 300)        # spread over the day, no long wait before the last
        self.run_until(MIDNIGHT + 86400 + 600)              # and the new day starts afresh
        self.assertGreater(len(self.sent), 1001)
        self.check_gaps()

    def test_the_limit_is_the_one_configured(self):
        self.fc = self.forecaster(limit=500)
        self.run_until(MIDNIGHT + 86400)
        self.assertEqual(len(self.sent), 499)
        self.assertAlmostEqual(self.sent[-1], LAST, delta=0.01)

    def test_circles_too(self):
        self.fc.use_box = False
        self.run_until(MIDNIGHT + 86400)
        self.assertEqual(len(self.sent), 999)
        self.assertAlmostEqual(self.sent[-1], LAST, delta=0.01)
        self.check_gaps()

    def test_nobody_looking_queries_start_only_when_they_would_go_to_waste(self):
        for box in (True, False):
            with self.subTest(box=box):
                self.t, self.sent = MIDNIGHT, []
                self.fc = self.forecaster()
                self.fc.use_box, self.fc.demand_path = box, NOBODY
                self.run_until(MIDNIGHT + 86400)
                self.assertAlmostEqual(self.sent[0], LAST - 998 * af.PLAN_GAP_S, delta=0.01)
                self.assertEqual(len(self.sent), 999)
                self.assertAlmostEqual(self.sent[-1], LAST, delta=0.01)
                self.check_gaps()

    def test_a_slow_loop_still_uses_them_all(self):
        self.fc.demand_path = NOBODY
        step = self.fc.step
        def slow():                                         # the loop's other work, as measured on the server
            self.t += 0.7
            step()
        self.fc.step = slow
        self.run_until(MIDNIGHT + 86400)
        self.assertEqual(len(self.sent), 999)
        self.assertAlmostEqual(self.sent[-1], LAST, delta=1)
        self.check_gaps()

    def test_started_late_the_20_seconds_win(self):
        self.t = MIDNIGHT + 86400 - 3600
        self.run_until(MIDNIGHT + 86400)
        self.assertEqual(len(self.sent), 180)
        self.check_gaps()

    def test_few_left_early_in_the_day_last_until_the_end(self):
        self.t = MIDNIGHT + 43200
        self.fc.budget.used = 989
        self.run_until(MIDNIGHT + 86400)
        self.assertEqual(len(self.sent), 10)
        self.assertAlmostEqual(self.sent[-1], LAST, delta=0.01)

    def test_errors_and_retries_keep_the_gap(self):
        def fail(n):
            code = {0: 500, 1: 429, 2: 401, 3: 404}.get(n % 40 // 10) if n % 10 == 0 else None
            return code and urllib.error.HTTPError("u", code, "no", {}, io.BytesIO())
        self.fail = fail
        self.fc.access.append(af.Access("other key", "k", af.QueryBudget(1000, clock=lambda: self.t)))
        self.t = MIDNIGHT + 86400 - 6 * 3600                # busy: many left, so every 20 s
        self.run_until(MIDNIGHT + 86400)
        self.assertGreater(len(self.sent), 200)
        self.check_gaps()

    def test_no_option_goes_below_20_seconds(self):
        self.assertEqual(af.Forecaster(min_interval=1).rate.floor, af.MIN_GAP_S)
        self.fc.budget.limit, self.fc.box_every_s = 0, 1
        self.run_until(MIDNIGHT + 600)
        self.assertEqual(len(self.sent), 30)
        self.check_gaps()

    def test_a_restart_keeps_the_gap_and_the_count(self):
        self.fc.load_request_log(self.log)
        self.run_until(MIDNIGHT + 30)                       # no file yet: the first request waits 20 s
        self.assertEqual(self.sent, [MIDNIGHT + 20])
        self.t = MIDNIGHT + 25                              # crashed, and back 5 s after the request
        self.fc = self.forecaster()
        self.fc.load_request_log(self.log)
        self.assertEqual(self.fc.budget.used, 1)
        self.run_until(MIDNIGHT + 50)
        self.assertEqual(self.sent, [MIDNIGHT + 20, MIDNIGHT + 40])

    def test_the_file_is_written_before_the_request(self):
        self.fc.load_request_log(self.log)
        self.t += 20
        def crash():
            with open(self.log) as f:
                self.assertEqual(json.load(f)["t"], self.t)
            raise KeyboardInterrupt
        self.fc.fetch_box = crash
        with self.assertRaises(KeyboardInterrupt):
            self.fc.step()

    def test_a_damaged_file_or_a_clock_set_back_waits_20_seconds(self):
        for text in ("{", "[]", json.dumps({"t": MIDNIGHT + 9999, "budgets": {}})):
            with self.subTest(text=text), open(self.log, "w") as f:
                f.write(text); f.flush()
                self.fc.load_request_log(self.log)
                self.assertFalse(self.fc.can_request(MIDNIGHT))
                self.assertFalse(self.fc.can_request(MIDNIGHT + 19))
                self.assertTrue(self.fc.can_request(MIDNIGHT + 20))


if __name__ == "__main__":
    unittest.main()
