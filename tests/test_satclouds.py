"""Tests for satclouds.py. Run with: python -m unittest discover tests"""
import base64, io, math, os, sys, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import numpy as np
import satclouds

PROJ = {"a": 6378137.0, "b": 6356752.31414, "h": 35786023.0, "lon0": -75.0}


def fake_file(cf1_at=None, cf1=80, bad_cloudy_at=None):
    """A small Cloud Cover Layers file covering the lower 48 at about 20 km, clear except where asked."""
    import h5py
    x = np.arange(-0.101, 0.039, 0.00056)          # radians, west to east
    y = np.arange(0.128, 0.044, -0.00056)          # radians, north to south
    shape = (len(y), len(x))
    cf = [np.zeros(shape, np.uint8) for _ in range(5)]
    dqf = np.full(shape, 2, np.uint8)              # clear sky is flagged "bad": there are no layers to measure
    tcf = np.zeros(shape, np.uint16)

    def cell(lat, lon):
        gx, gy, _ = satclouds.to_fixed_grid(np.array(lat), np.array(lon), PROJ)
        return int(np.argmin(abs(y - gy))), int(np.argmin(abs(x - gx)))

    if cf1_at:
        r, c = cell(*cf1_at)
        cf[0][r - 1:r + 2, c - 1:c + 2] = cf1
        dqf[r - 1:r + 2, c - 1:c + 2] = 0
        tcf[r - 1:r + 2, c - 1:c + 2] = 50000
    if bad_cloudy_at:
        r, c = cell(*bad_cloudy_at)
        cf[2][r - 1:r + 2, c - 1:c + 2] = 60
        tcf[r - 1:r + 2, c - 1:c + 2] = 40000      # cloudy, but the layers couldn't be worked out
    buf = io.BytesIO()
    with h5py.File(buf, "w") as f:
        f["x"], f["y"] = x, y
        p = f.create_dataset("goes_imager_projection", data=0)
        p.attrs["semi_major_axis"] = [PROJ["a"]]
        p.attrs["semi_minor_axis"] = [PROJ["b"]]
        p.attrs["perspective_point_height"] = [PROJ["h"]]
        p.attrs["longitude_of_projection_origin"] = [PROJ["lon0"]]
        for i, a in enumerate(cf, 1):
            f[f"CF{i}"] = a
        f["DQF"], f["TCF"] = dqf, tcf
    return buf.getvalue()


def at(cover, band, lat, lon):
    r = int((satclouds.BOX[1] - lat) / satclouds.STEP)
    c = int((lon - satclouds.BOX[2]) / satclouds.STEP)
    return int(cover[band, r, c])


class Projection(unittest.TestCase):
    def test_matches_the_goes_r_users_guide_example(self):
        # GOES-R Product User's Guide, volume 3, section 5.1.2.8.1: a point in Georgia seen from GOES-East.
        x, y, seen = satclouds.to_fixed_grid(np.array(33.846162), np.array(-84.690932), PROJ)
        self.assertAlmostEqual(float(x), -0.024052, places=6)
        self.assertAlmostEqual(float(y), 0.095340, places=6)
        self.assertTrue(seen)

    def test_the_far_side_of_the_earth_is_not_seen(self):
        self.assertFalse(satclouds.to_fixed_grid(np.array(0.0), np.array(105.0), PROJ)[2])


@unittest.skipIf(satclouds.h5py is None, "h5py isn't installed")
class Decode(unittest.TestCase):
    def test_puts_cloud_where_it_is_and_clear_sky_is_clear(self):
        c = satclouds.decode(fake_file(cf1_at=(40.0, -100.0), bad_cloudy_at=(35.0, -85.0)))
        self.assertEqual(c.shape, (5, 280, 635))
        self.assertEqual(at(c, 0, 40.0, -100.0), 80)
        self.assertEqual(at(c, 1, 40.0, -100.0), 0)
        self.assertEqual(at(c, 0, 45.0, -90.0), 0)                     # clear, even though flagged "bad"
        self.assertEqual(at(c, 2, 35.0, -85.0), satclouds.NONE)        # cloudy with bad layers: no reading
        self.assertEqual(at(c, 0, 23.1, -127.4), satclouds.NONE)       # off the Pacific coast, outside the file's area


class Area(unittest.TestCase):
    def setUp(self):
        cover = np.zeros((5, 280, 635), np.uint8)
        cover[0, 110, 270] = 77                                        # the cell at 39.95 N, 100.45 W
        self.scan = satclouds.Scan(cover, 1_798_035_070)

    def test_cuts_out_the_circle_as_a_box(self):
        a = self.scan.area(40.0, -100.0, 30)
        self.assertEqual(a["t"], 1_798_035_070)
        self.assertEqual(a["bands_ft"], satclouds.BANDS_FT)
        cells = base64.b64decode(a["cover"])
        self.assertEqual(len(cells), 5 * a["nx"] * a["ny"])
        self.assertLessEqual(a["north"], 41.0)
        self.assertGreaterEqual(a["north"], 40.5)
        self.assertAlmostEqual(a["ny"] * a["step"], 1.0, delta=0.21)
        # The marked cell lands where north/west/step say it is.
        r = round((a["north"] - 39.95) / a["step"] - 0.5)
        c = round((-100.45 - a["west"]) / a["step"] - 0.5)
        self.assertEqual(cells[r * a["nx"] + c], 77)

    def test_nothing_outside_the_grid_or_where_nothing_was_seen(self):
        self.assertIsNone(self.scan.area(10.0, -150.0, 30))
        self.assertIsNone(satclouds.Scan(np.full((5, 280, 635), satclouds.NONE, np.uint8), 0).area(40.0, -100.0, 30))


class Listing(unittest.TestCase):
    def test_finds_the_newest_scan_and_its_time(self):
        keys = ["ABI-L2-CCLC/2026/359/18/OR_ABI-L2-CCLC-M6_G19_s20263591826174_e1_c1.nc",
                "ABI-L2-CCLC/2026/359/18/OR_ABI-L2-CCLC-M6_G19_s20263591831174_e1_c1.nc"]
        listing = "".join(f"<Key>{k}</Key>" for k in keys).encode()
        now = satclouds.scan_time(keys[1]) + 300
        self.assertEqual(satclouds.latest(now, get=lambda url: listing), keys[1])
        self.assertEqual(satclouds.scan_time(keys[1]), 1798223477.0)    # 2026-12-25 18:31:17 UTC
        self.assertIsNone(satclouds.latest(now, get=lambda url: b""))


if __name__ == "__main__":
    unittest.main()
