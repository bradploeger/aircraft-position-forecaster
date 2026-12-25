"""Tests for goes.py and cloud3d.py: decoding, reprojection, merging, the volume and the answer's format.
Run from the repository root: python -m unittest discover tests"""
import gzip, io, json, os, struct, sys, unittest
from datetime import datetime, timezone
import numpy as np
import h5py

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import goes, cloud3d

EAST = goes.Projection(-75.0)
WEST = goes.Projection(-137.0)


def fake_file(proj=EAST, ny=300, nx=500, cf=None, acha=False, x_off=-0.10122, y_off=0.1281, t="2026-12-25T18:31:17.4Z"):
    """A small NetCDF4/HDF5 file laid out like the real ABI-L2-CCLC (or ACHAC) product."""
    buf = io.BytesIO()
    with h5py.File(buf, "w") as f:
        f.attrs["time_coverage_start"] = np.bytes_(t)
        x = f.create_dataset("x", data=np.arange(nx, dtype=np.int16))
        x.attrs["scale_factor"] = np.array([0.00028], np.float32)
        x.attrs["add_offset"] = np.array([x_off], np.float32)
        y = f.create_dataset("y", data=np.arange(ny, dtype=np.int16))
        y.attrs["scale_factor"] = np.array([-0.00028], np.float32)
        y.attrs["add_offset"] = np.array([y_off], np.float32)
        p = f.create_dataset("goes_imager_projection", data=np.int32(0))
        p.attrs["perspective_point_height"] = np.array([proj.h])
        p.attrs["semi_major_axis"] = np.array([proj.a])
        p.attrs["semi_minor_axis"] = np.array([proj.b])
        p.attrs["longitude_of_projection_origin"] = np.array([proj.lon0])
        p.attrs["sweep_angle_axis"] = np.bytes_(b"x")
        if acha:
            ht = f.create_dataset("HT", data=cf if cf is not None else np.full((ny, nx), 30000, np.uint16))
            ht.attrs["scale_factor"] = np.array([0.3052037], np.float32)
            ht.attrs["add_offset"] = np.array([0.0], np.float32)
            ht.attrs["_FillValue"] = np.array([65535], np.uint16)
        else:
            for i in range(1, 6):
                f.create_dataset(f"CF{i}", data=cf[i - 1] if cf is not None else np.full((ny, nx), 20 * i, np.uint8))
    return buf.getvalue()


class Projection(unittest.TestCase):
    def test_round_trip(self):
        lat, lon = np.meshgrid(np.arange(20, 55, 2.5), np.arange(-125, -65, 2.5), indexing="ij")
        x, y, _ = goes.to_scan(lat, lon, EAST)
        la, lo = goes.from_scan(x, y, EAST)
        np.testing.assert_allclose(la, lat, atol=1e-7)
        np.testing.assert_allclose(lo, lon, atol=1e-7)

    def test_known_point(self):
        # The real GOES-19 CONUS file says its centre pixel is at 30.08 N, 87.10 W; the PUG formula gives 30.02, -87.03
        lat, lon = goes.from_scan(-0.10122 + 0.00028 * 250, 0.1281 - 0.00028 * 150, EAST)
        self.assertAlmostEqual(float(lat), 30.02, places=1)
        self.assertAlmostEqual(float(lon), -87.03, places=1)

    def test_sub_point_and_zenith(self):
        x, y, z = goes.to_scan(0.0, -75.0, EAST)
        self.assertAlmostEqual(float(x), 0, places=9)
        self.assertAlmostEqual(float(y), 0, places=9)
        self.assertAlmostEqual(float(z), 0, places=6)
        self.assertGreater(float(goes.to_scan(47.6, -122.3, EAST)[2]), float(goes.to_scan(47.6, -122.3, WEST)[2]))

    def test_off_the_earth(self):
        lat, lon = goes.from_scan(0.2, 0.2, EAST)
        self.assertTrue(np.isnan(lat) and np.isnan(lon))

    def test_parallax_moves_away_from_the_satellite(self):
        # Seen from the east, a cloud high over Seattle appears further from the sub-point, i.e. to the west/north
        x0, y0, _ = goes.to_scan(47.6, -122.3, EAST, 0)
        x1, y1, _ = goes.to_scan(47.6, -122.3, EAST, 10)
        self.assertLess(x1, x0)
        self.assertGreater(y1, y0)


class Decoding(unittest.TestCase):
    def test_ccl(self):
        cf = np.zeros((5, 300, 500), np.uint8)
        cf[0, 0, 0], cf[0, 0, 1], cf[0, 0, 2], cf[0, 0, 3] = 100, 128, 255, 48
        f = goes.decode_ccl(fake_file(cf=cf))
        self.assertEqual(f.proj, EAST)
        self.assertAlmostEqual(f.x0, -0.10122, places=6)
        self.assertAlmostEqual(f.dx, 0.00028, places=7)
        self.assertAlmostEqual(f.dy, -0.00028, places=7)
        self.assertEqual(f.time, datetime(2026, 12, 25, 18, 31, 17, 400000, tzinfo=timezone.utc))
        a = f.fields["cf1"]
        self.assertEqual(a[0, 0], 1.0)
        self.assertTrue(np.isnan(a[0, 1]) and np.isnan(a[0, 2]))          # off the disk, fill
        self.assertAlmostEqual(float(a[0, 3]), 0.48, places=6)

    def test_acha(self):
        ht = np.full((300, 500), 65535, np.uint16)
        ht[5, 5] = 32768                                                   # about 10 km
        f = goes.decode_acha(fake_file(cf=ht, acha=True))
        self.assertTrue(np.isnan(f.fields["top"][0, 0]))
        self.assertAlmostEqual(float(f.fields["top"][5, 5]), 32768 * 0.3052037 / 1000, places=3)

    def test_rejects_other_sweep(self):
        buf = io.BytesIO(fake_file())
        with h5py.File(buf, "r+") as f:
            f["goes_imager_projection"].attrs["sweep_angle_axis"] = np.bytes_(b"y")
        with self.assertRaises(ValueError):
            goes.decode_ccl(buf.getvalue())

    def test_scan_time_from_name(self):
        k = "ABI-L2-CCLC/2026/359/18/OR_ABI-L2-CCLC-M6_G19_s20263591831174_e20263591833548_c20263591835372.nc"
        self.assertEqual(goes.scan_time(k), datetime(2026, 12, 25, 18, 31, 17, tzinfo=timezone.utc))

    def test_latest_picks_newest_scan(self):
        listing = ("<ListBucketResult><Key>ABI-L2-CCLC/2026/359/18/OR_ABI-L2-CCLC-M6_G19_s20263591831174_e1_c1.nc</Key>"
                   "<Key>ABI-L2-CCLC/2026/359/18/OR_ABI-L2-CCLC-M6_G19_s20263591836174_e1_c1.nc</Key></ListBucketResult>").encode()
        now = datetime(2026, 12, 25, 18, 40, tzinfo=timezone.utc)
        self.assertIn("s20263591836174", goes.latest("noaa-goes19", now=now, load=lambda url: listing))


class Reprojection(unittest.TestCase):
    def test_marked_pixel_lands_where_it_should(self):
        cf = np.zeros((5, 300, 500), np.uint8)
        lat, lon = 47.6, -122.3                     # Seattle: far from GOES-East, so a high cloud shifts a lot
        x, y, _ = goes.to_scan(lat, lon, EAST, goes.BAND_MID_KM[4])
        i, j = round((x - -0.10122) / 0.00028), round((y - 0.1281) / -0.00028)
        cf[4, j, i] = 100
        f = goes.decode_ccl(fake_file(cf=cf))
        g = goes.Grid()
        out = goes.reproject(f, "cf5", g, goes.BAND_MID_KM[4])
        jj, ii = np.unravel_index(np.nanargmax(out), out.shape)
        self.assertAlmostEqual(g.lats()[jj], lat, delta=0.15)
        self.assertAlmostEqual(g.lons()[ii], lon, delta=0.15)
        # the same pixel sampled as if it were at the surface lands somewhere else: that is the parallax
        flat = goes.reproject(f, "cf5", g, 0.0)
        self.assertNotEqual(np.nanargmax(flat), np.nanargmax(out))

    def test_outside_the_image_is_no_data(self):
        f = goes.decode_ccl(fake_file(ny=20, nx=20))
        out = goes.reproject(f, "cf1", goes.Grid(), 0.5)
        self.assertTrue(np.isnan(out).mean() > 0.95)


class Merging(unittest.TestCase):
    def setUp(self):
        self.g = goes.Grid()
        # West's CONUS sector, roughly where the real GOES-18 file puts it
        self.e = goes.decode_ccl(fake_file(EAST, cf=np.full((5, 300, 500), 80, np.uint8)))
        self.w = goes.decode_ccl(fake_file(WEST, cf=np.full((5, 300, 500), 20, np.uint8), x_off=-0.06986))

    def test_one_satellite(self):
        m = goes.merge([self.e], "cf1", self.g)
        self.assertAlmostEqual(float(np.nanmax(m)), 0.8, places=5)

    def test_weights_favour_the_closer_satellite(self):
        m = goes.merge([self.e, self.w], "cf1", self.g)
        g = self.g
        j = int(round((g.north - 40.0) / g.step))
        east_coast, west_coast = m[j, int(round((-75 - g.west) / g.step))], m[j, int(round((-123 - g.west) / g.step))]
        self.assertGreater(east_coast, 0.7)                  # nearly all East
        self.assertLess(west_coast, 0.5)                     # mostly West
        self.assertTrue(((m >= 0.2 - 1e-6) & (m <= 0.8 + 1e-6))[np.isfinite(m)].all())

    def test_west_fills_what_east_cannot_see(self):
        both = np.isfinite(goes.merge([self.e, self.w], "cf1", self.g)).sum()
        self.assertGreater(both, np.isfinite(goes.merge([self.e], "cf1", self.g)).sum())

    def test_missing_satellite_is_skipped(self):
        np.testing.assert_array_equal(np.isnan(goes.merge([self.e, None], "cf1", self.g)), np.isnan(goes.merge([self.e], "cf1", self.g)))


SMALL = goes.Grid(north=40.0, west=-100.0, step=0.1, ny=10, nx=10)


def bands(values):
    return np.stack([np.full((SMALL.ny, SMALL.nx), v, np.float32) for v in values])


class Volume(unittest.TestCase):
    def z(self, km):
        return int(round((km - cloud3d.Z0) / cloud3d.DZ))

    def test_bands_fill_their_heights(self):
        v = cloud3d.satellite_profile(bands([0, 0, 0.5, 0, 0]))
        self.assertEqual(v[self.z(2.5), 0, 0], 0)           # 8,200 ft: band 2
        self.assertEqual(v[self.z(4.0), 0, 0], 0.5)         # 13,100 ft: band 3
        self.assertEqual(v[self.z(5.0), 0, 0], 0.5)
        self.assertEqual(v[self.z(6.0), 0, 0], 0)           # 19,700 ft: band 4

    def test_top_band_reaches_the_cloud_top(self):
        top = np.full((SMALL.ny, SMALL.nx), np.nan, np.float32)
        top[0, 0] = 13.0
        v = cloud3d.satellite_profile(bands([0, 0, 0, 0, 1]), top)
        self.assertEqual(v[self.z(12.5), 0, 0], 1)          # up to the measured top
        self.assertEqual(v[self.z(12.5), 1, 1], 0)          # elsewhere up to BAND_TOP_KM only
        self.assertEqual(v[self.z(10.5), 1, 1], 1)

    def test_nothing_above_a_low_top(self):
        top = np.full((SMALL.ny, SMALL.nx), 2.0, np.float32)
        v = cloud3d.satellite_profile(bands([1, 1, 1, 1, 1]), top)
        self.assertEqual(v[self.z(1.0), 0, 0], 1)
        self.assertEqual(v[self.z(4.0), 0, 0], 0)

    def test_no_data_stays_no_data(self):
        v = cloud3d.satellite_profile(bands([np.nan] * 5))
        self.assertTrue(np.isnan(v[: self.z(10)]).all())

    def station(self, layers, lat=39.6, lon=-99.6, elev_ft=1000):
        return {"id": "KXXX", "lat": lat, "lon": lon, "elev_ft": elev_ft, "t": 0, "layers": layers}

    def test_metar_clears_below_the_base_and_adds_hidden_layer(self):
        v = cloud3d.satellite_profile(bands([0.6, 0, 0, 0, 1]))          # satellite: some low cloud, cirrus on top
        n = cloud3d.apply_metars(v, [self.station([["OVC", 6000]])], SMALL)  # base 7,000 ft MSL = 2.13 km
        self.assertEqual(n, 1)
        j, i = 4, 4                                                       # the airport's cell
        self.assertLess(v[self.z(1.0), j, i], 0.05)                       # under the base: cleared
        self.assertGreater(v[self.z(2.5), j, i], 0.95)                    # the overcast the satellite couldn't see
        self.assertEqual(v[self.z(10.0), j, i], 1)                        # above what the station sees: satellite
        far = cloud3d.satellite_profile(bands([0.6, 0, 0, 0, 1]))
        cloud3d.apply_metars(far, [self.station([["OVC", 6000]], lat=45, lon=-90)], SMALL)
        self.assertAlmostEqual(float(far[self.z(1.0), j, i]), 0.6, places=5)   # too far away to matter

    def test_clear_report_clears_up_to_ceilometer(self):
        v = cloud3d.satellite_profile(bands([1, 1, 1, 0, 0]))
        cloud3d.apply_metars(v, [self.station([])], SMALL)
        self.assertLess(v[self.z(2.5), 4, 4], 0.05)                       # 8,200 ft MSL, 7,200 above the field
        self.assertEqual(v[self.z(5.0), 4, 4], 1)                         # above 13,000 ft MSL: satellite only

    def test_nearest_report_wins(self):
        v = cloud3d.satellite_profile(bands([1, 0, 0, 0, 0]))
        a, b = self.station([], lat=40.0, lon=-100.0), self.station([["OVC", 500]], lat=39.2, lon=-99.2)
        cloud3d.apply_metars(v, [a, b], SMALL)
        self.assertLess(v[self.z(0.5), 0, 0], 0.1)                        # next to the clear one
        self.assertGreater(v[self.z(0.5), 8, 8], 0.9)                     # next to the overcast one


class Format(unittest.TestCase):
    def make(self):
        cf = bands([0.5, 0, 0, 0, 0])
        cf[:, 0, 0] = np.nan
        radar = np.zeros((cloud3d.NZ, SMALL.ny, SMALL.nx), np.uint8)
        radar[0, 2, 3] = 45
        cloud, dbz, _ = cloud3d.build(cf, None, [], SMALL, radar)
        meta = {"time": "2026-12-25T18:31:17Z", "radar_time": "2026-12-25T18:30:00Z", "airports": 0, "attribution": "test"}
        return cloud3d.Volume(cloud, dbz, SMALL, meta)

    def test_national_answer(self):
        v = self.make()
        body = gzip.decompress(v.us)
        n = struct.unpack("<I", body[:4])[0]
        head = json.loads(body[4:4 + n])
        self.assertEqual((head["nz"], head["ny"], head["nx"]), (cloud3d.NZ, 10, 10))
        self.assertEqual(head["planes"], ["cloud", "dbz"])
        self.assertEqual((head["north"], head["west"], head["step"], head["z0"], head["dz"]), (40.0, -100.0, 0.1, 0.5, 0.5))
        self.assertEqual(head["max_dbz"], 45)
        self.assertEqual(len(body), 4 + n + 2 * cloud3d.NZ * 100)
        h, cloud, dbz = cloud3d.unpack(body)
        self.assertEqual(cloud[0, 0, 0], cloud3d.NO_DATA)
        self.assertEqual(cloud[0, 5, 5], 50)
        self.assertEqual(cloud[10, 5, 5], 0)
        self.assertEqual(dbz[0, 2, 3], 45)
        # cell order: west to east, then north to south, then bottom to top
        self.assertEqual(body[4 + n + 2 * 10 + 3 + cloud3d.NZ * 100], 45)

    def test_area_cut(self):
        v = self.make()
        h, cloud, dbz = cloud3d.unpack(v.area(39.7, -99.7, 10))
        self.assertEqual(h["north"], round(SMALL.north - SMALL.step * round((SMALL.north - h["north"]) / SMALL.step), 4))
        j, i = round((40.0 - h["north"]) / 0.1), round((h["west"] + 100.0) / 0.1)
        np.testing.assert_array_equal(cloud, v.cloud[:, j:j + h["ny"], i:i + h["nx"]])
        self.assertIsNone(v.area(10.0, 10.0, 30))

    def test_unpack_rejects_wrong_length(self):
        with self.assertRaises(ValueError):
            cloud3d.unpack(gzip.decompress(self.make().us)[:-1])


class SharedDownload(unittest.TestCase):
    def test_reuses_satclouds_file(self):
        key = "ABI-L2-CCLC/2026/359/18/OR_ABI-L2-CCLC-M6_G19_s20263591836174_e1_c1.nc"
        listing = f"<ListBucketResult><Key>{key}</Key></ListBucketResult>".encode()
        fetched = []

        def load(url):
            if "list-type" in url:
                return listing
            fetched.append(url)
            return fake_file()

        class Sat:
            pass
        sat = Sat()
        sat.key, sat.data = key, fake_file()
        c = cloud3d.Cloud3D(load=load, sat=sat)
        f = c._fetch("east", "noaa-goes19", "ABI-L2-CCLC", goes.decode_ccl)
        self.assertEqual(fetched, [])                      # satclouds already had it
        self.assertEqual(f.proj, EAST)
        sat.key = "something older"
        c._keys.clear()
        c._fetch("east", "noaa-goes19", "ABI-L2-CCLC", goes.decode_ccl)
        self.assertEqual(len(fetched), 1)                  # not the same file: downloaded


class Endpoint(unittest.TestCase):
    """The HTTP routes, with a built volume and no network."""

    def test_routes(self):
        import threading, urllib.request, urllib.error, feed_server
        from http.server import ThreadingHTTPServer
        v = Format().make()

        class Fake:
            volume, error = v, False

            def current(self):
                return v

            def answer(self, vol, lat, lon, nm):
                b = vol.area(lat, lon, nm)
                return b and gzip.compress(b)

        class FakeFeed:
            gen, n = 0, 0
            leads = np.array([0.0])

            def refresh(self):
                pass

        feed_server.Handler.cloud3d, feed_server.Handler.feed = Fake(), FakeFeed()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), feed_server.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            with urllib.request.urlopen(base + "/v2/clouds/us") as r:
                self.assertEqual(r.headers["Content-Type"], "application/octet-stream")
                h, cloud, _ = cloud3d.unpack(r.read())
                self.assertEqual(h["nx"], 10)
            req = urllib.request.Request(base + "/v2/clouds/3d/39.7/-99.7/30", headers={"Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req) as r:
                self.assertEqual(r.headers["Content-Encoding"], "gzip")
                cloud3d.unpack(gzip.decompress(r.read()))
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(base + "/v2/clouds/3d/10/10/30")
            self.assertEqual(e.exception.code, 404)
            feed_server.Handler.cloud3d = None
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(base + "/v2/clouds/us")
            self.assertEqual(e.exception.code, 503)
        finally:
            srv.shutdown()
            feed_server.Handler.cloud3d = None


if __name__ == "__main__":
    unittest.main()
