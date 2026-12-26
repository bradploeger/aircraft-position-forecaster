"""Keeping bad data out of the error model, and impossible speeds out of the forecasts. No network."""
import os, sys, unittest

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import adsb_forecaster as af

NOW = 1_798_243_200.0
BIN = 2                        # 60 to 90 s


def track(t=NOW, lat=40.0, lon=-100.0, gs=450.0, **kw):
    return af.Track("abc123", t, lat, lon, 35000, gs, 90.0, **kw)


def ahead(nm):
    lat, lon, _ = af.destination(40.0, -100.0, 90.0, nm)
    return float(lat), float(lon)


def report(t_ago, lat, lon, **kw):
    return dict({"hex": "abc123", "lat": lat, "lon": lon, "seen_pos": t_ago, "alt_baro": 35000}, **kw)


class Sigma(unittest.TestCase):
    def learned(self, sigma=0.5, n=2000):
        em, rng = af.ErrorModel(), np.random.default_rng(1)
        for e in np.abs(rng.normal(0, sigma, n)):
            em.update("cruise", 70, float(e))
        return em

    def rms(self, em):
        return em.mse["cruise"][BIN] ** 0.5

    def test_one_far_sample_is_dropped_and_counted(self):
        em = self.learned()
        before, n = self.rms(em), em.n["cruise"][BIN]
        em.update("cruise", 70, 765.0)
        self.assertEqual((self.rms(em), em.n["cruise"][BIN]), (before, n))
        self.assertEqual(em.dropped["cruise"], {"speed": 0, "sigma": 1})

    def test_ordinary_misses_are_kept(self):
        em = self.learned()
        self.assertEqual(em.dropped["cruise"]["sigma"], 0)
        self.assertAlmostEqual(self.rms(em), 0.5, delta=0.1)

    def test_sigma_grows_when_forecasts_really_get_worse(self):
        em, rng = self.learned(), np.random.default_rng(2)
        for e in np.abs(rng.normal(0, 10.0, 2000)):
            em.update("cruise", 70, float(e))
        self.assertAlmostEqual(self.rms(em), 10.0, delta=2.0)

    def test_the_limit_does_not_shrink_below_the_prior(self):
        em = af.ErrorModel()
        for _ in range(2000):
            em.update("cruise", 70, 0.0)
        em.update("cruise", 70, 1.0)
        self.assertEqual(em.dropped["cruise"]["sigma"], 0)

    def test_an_inflated_figure_recovers(self):
        em = self.learned()
        em.mse["cruise"][BIN] = 76.5 ** 2                  # as learned before bad samples were dropped
        for e in np.abs(np.random.default_rng(3).normal(0, 0.5, 1500)):
            em.update("cruise", 70, float(e))
        self.assertLess(self.rms(em), 0.7)

    def test_counts_are_saved_and_old_files_still_load(self):
        em = self.learned(); em.dropped["route"]["speed"] = 7
        d = em.to_json()
        em2 = af.ErrorModel(); em2.from_json(d)
        self.assertEqual(em2.dropped["route"], {"speed": 7, "sigma": 0})
        del d["dropped"]
        em3 = af.ErrorModel(); em3.from_json(d)
        self.assertEqual(em3.dropped["route"], {"speed": 0, "sigma": 0})


class Speed(unittest.TestCase):
    def setUp(self):
        self.fc = af.Forecaster(clock=lambda: NOW)

    def score(self, old, new):
        self.fc.to_learn, self.fc.learn_since = [(old, new)], NOW - 1000    # waited long enough to be scored
        self.fc._learn([])
        return int(self.fc.err.n["cruise"].sum()), self.fc.err.dropped["cruise"]["speed"]

    def test_a_jump_over_700_knots_is_left_out(self):
        self.assertEqual(self.score(track(), track(NOW + 60, *ahead(20))), (0, 1))

    def test_a_forecast_over_700_knots_is_left_out(self):
        self.assertEqual(self.score(track(gs=11729.0), track(NOW + 60, *ahead(7.5))), (0, 1))

    def test_a_fast_jet_counts_even_over_a_short_gap(self):
        self.assertEqual(self.score(track(gs=680.0), track(NOW + 10, *ahead(680 * 10 / 3600 + 0.5))), (1, 0))

    def test_the_limit_depends_on_the_type(self):
        self.fc.info.update("abc123", {"t": "C172"}, NOW)
        self.assertEqual(self.score(track(gs=120.0), track(NOW + 60, *ahead(8))), (0, 1))       # 480 kt
        self.fc.info.update("abc123", {"t": "B738"}, NOW)
        self.assertEqual(self.score(track(), track(NOW + 60, *ahead(8))), (1, 1))

    def test_where_the_type_comes_from(self):
        self.assertEqual(self.fc.max_gs("abc123"), 700.0)                    # nothing known
        self.fc.info.update("abc123", {"category": "A7"}, NOW)
        self.assertEqual(self.fc.max_gs("abc123"), 220.0)
        self.fc.db = type("DB", (), {"by_hex": lambda self, hx: {"t": "PC12"}})()
        self.assertEqual(self.fc.max_gs("abc123"), 500.0)
        self.fc.info.update("abc123", {"t": "SR22"}, NOW)
        self.assertEqual(self.fc.max_gs("abc123"), 300.0)

    def test_each_type_is_listed_once(self):
        types = [t for _, ts in af.GS_LIMITS.values() for t in ts.split()]
        self.assertEqual(len(types), len(set(types)))
        self.assertTrue(all(2 <= len(t) <= 4 for t in types))

    def ingest(self, old, ac):
        self.fc.tracks["abc123"] = old
        self.fc.ingest(self.fc.cands[0], {"now": NOW * 1000, "ac": [ac]}, NOW)
        return self.fc.tracks["abc123"]

    def test_no_speed_in_a_report_older_than_the_radar_fix(self):
        """The report replaces the radar fix. 3 NM in "1 s" used to come out as over 10,000 knots."""
        tr = self.ingest(track(NOW - 5, src="swim"), report(12, *ahead(-3)))
        self.assertEqual((tr.src, tr.gs, tr.trk), ("adsb", 450.0, 90.0))

    def test_no_speed_is_worked_out_from_a_usable_gap(self):
        tr = self.ingest(track(NOW - 60, gs=300.0), report(0, *ahead(7.5)))
        self.assertAlmostEqual(tr.gs, 450.0, delta=1)

    def test_a_reported_speed_is_kept_when_only_the_track_is_missing(self):
        tr = self.ingest(track(NOW - 60), report(0, *ahead(7.5), gs=440.0))
        self.assertEqual(tr.gs, 440.0)

    def test_a_jump_keeps_the_aircraft_at_its_new_position(self):
        lat, lon = ahead(300)
        tr = self.ingest(track(NOW - 60), report(0, lat, lon))
        self.assertEqual((tr.lat, tr.lon, tr.gs), (lat, lon, 450.0))


if __name__ == "__main__":
    unittest.main()
