"""Learning how much a SWIM radar fix is worth against ADS-B. No network."""
import os, sys, unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import adsb_forecaster as af


def err_model(sigma_per_min=0.6):
    """An ErrorModel that has learned ADS-B forecast error growing steadily with age, in cruise."""
    em = af.ErrorModel()
    for i in range(em.NBINS):
        age = (i + 0.5) * em.BIN_S
        for _ in range(em.MIN_SAMPLES):
            em.update("cruise", age, sigma_per_min * age / 60)
    return em


class FakeStore:
    def __init__(self):
        self.positions = []

    def recent_positions(self, now):
        return self.positions

    def airports(self, *a):
        return "", ""


class FakeSwim:
    def __init__(self):
        self.store = FakeStore()
        self.ladd = None
        self.cfg = {"nasr_dir": "nasr"}

    def plan_for(self, hx, callsign):
        return None

    def paths_for_plans(self, items):
        return [None] * len(items)


def radar_fix(hx, t, lat, lon):
    return SimpleNamespace(hex=hx, callsign="TST1", pos_t=t, pos_lat=lat, pos_lon=lon, pos_trk=90.0,
                           pos_gs=450.0, pos_alt=35000, assigned_alt=None)


class Radar(unittest.TestCase):
    def test_too_few_pairs_keeps_the_default(self):
        self.assertEqual(af.RadarModel().equivalent_age("cruise", err_model()), af.SWIM_PREFER_S)

    def test_radar_error_becomes_an_equivalent_adsb_age(self):
        rm = af.RadarModel()
        for _ in range(200):
            rm.update("cruise", 0.3)                       # radar 0.3 NM off
        # ADS-B is 0.3 NM off after 30 s at 0.6 NM a minute
        self.assertAlmostEqual(rm.equivalent_age("cruise", err_model()), 30, delta=3)
        # Other phases borrow from all of them together until they have their own
        self.assertGreater(rm.equivalent_age("terminal", err_model()), 0)

    def test_pairs_too_far_apart_are_ignored_and_bad_radar_is_capped(self):
        rm = af.RadarModel()
        for _ in range(200):
            rm.update("cruise", 10.0)                      # a mismatched aircraft, not radar error
        self.assertEqual(rm.n["cruise"], 0)
        for _ in range(200):
            rm.update("cruise", 2.9)
        self.assertEqual(rm.equivalent_age("cruise", err_model()), af.RadarModel.MAX_AGE_S)

    def test_saved_and_restored(self):
        rm = af.RadarModel()
        for _ in range(150):
            rm.update("climb_desc", 0.4)
        rm2 = af.RadarModel(); rm2.from_json(rm.to_json())
        self.assertEqual(rm2.n["climb_desc"], 150)
        self.assertAlmostEqual(rm2.mse["climb_desc"], 0.16)

    def test_merge_measures_radar_against_a_fresh_adsb_fix(self):
        now = 1_798_243_200.0
        fc = af.Forecaster(clock=lambda: now, swim=FakeSwim())
        fc.tracks["abc123"] = af.Track("abc123", now - 2, 40.0, -100.0, 35000, 450.0, 90.0, flight="TST1")
        # Radar fix 2 s after the ADS-B fix, at the projected spot plus 0.2 NM north
        plat, plon, _ = af.destination(40.0, -100.0, 90.0, 450.0 * 2 / 3600)
        fc.swim.store.positions = [radar_fix("abc123", now, plat + 0.2 / 60, plon)]
        fc.merge_swim(now)
        self.assertEqual(fc.radar.n["cruise"], 1)
        self.assertAlmostEqual(fc.radar.mse["cruise"] ** 0.5, 0.2, delta=0.01)
        self.assertEqual(fc.tracks["abc123"].src, "adsb")  # the ADS-B fix is kept
        # A radar fix 30 s after the ADS-B one isn't compared
        fc.swim.store.positions = [radar_fix("abc123", now + 30, plat, plon + 0.1)]
        fc.merge_swim(now + 30)
        self.assertEqual(fc.radar.n["cruise"], 1)

    def test_learned_age_is_used_to_choose_between_fixes_and_to_age_positions(self):
        now = 1_798_243_200.0
        fc = af.Forecaster(clock=lambda: now, swim=FakeSwim())
        fc.err = err_model()
        for _ in range(200):
            fc.radar.update("cruise", 0.5)                 # = ADS-B 50 s old
        fc.refresh_radar_ages(now)
        self.assertAlmostEqual(fc.radar_age("cruise"), 50, delta=3)
        fc.tracks["abc123"] = af.Track("abc123", now - 40, 40.0, -100.0, 35000, 450.0, 90.0, flight="TST1")
        fc.swim.store.positions = [radar_fix("abc123", now, 40.0, -99.9)]
        fc.merge_swim(now)                                 # 40 s newer, but radar is worth 50 s less: ADS-B kept
        self.assertEqual(fc.tracks["abc123"].src, "adsb")
        tr = af.Track("x", now - 10, 40.0, -100.0, 35000, 450.0, 90.0, src="swim")
        self.assertAlmostEqual(fc.position_age(tr, now), 10 + fc.radar_age("cruise"))


if __name__ == "__main__":
    unittest.main()
