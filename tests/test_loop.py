"""MSCLO's loop: motion estimates, keeping and saving pictures, object storage signing, and the loop's routes. No network."""
import base64, gzip, hashlib, json, os, sys, threading, time, unittest, urllib.error, urllib.request
from datetime import datetime, timedelta, timezone
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import cloud3d, goes, motion, objstore


def blobs(seed=1, shape=(350, 700)):
    """A cloudy-looking field: smoothed noise, clipped so there are clear gaps."""
    rng = np.random.default_rng(seed)
    a = motion._gauss(rng.random((shape[0] + 20, shape[1] + 20)), 4)[10:-10, 10:-10]
    a = (a - a.mean()) / a.std()
    return np.clip(a * 0.5, 0, 1).astype(np.float32)


class Motion(unittest.TestCase):
    def test_whole_cell_move(self):
        a = blobs()
        dy, dx, ok = motion.estimate(a, motion._shift(a, 3, 5))
        self.assertGreater(ok.mean(), 0.8)
        self.assertAlmostEqual(float(np.median(dy[ok])), 3, delta=0.05)
        self.assertAlmostEqual(float(np.median(dx[ok])), 5, delta=0.05)

    def test_part_of_a_cell(self):
        a = blobs(2)
        half = np.zeros_like(a)
        half[:, 1:] = 0.5 * (a[:, 1:] + a[:, :-1])          # half a cell east
        dy, dx, ok = motion.estimate(a, motion._shift(half, 0, 2))
        self.assertAlmostEqual(float(np.median(dx[ok])), 2.5, delta=0.1)

    def test_clear_sky_borrows_from_neighbours(self):
        a = blobs(3)
        a[:, :300] = 0                                       # the west is clear
        dy, dx, ok = motion.estimate(a, motion._shift(a, -2, 4))
        self.assertFalse(ok[:, :20].any())
        filled = motion.fill(dx, ok)
        self.assertAlmostEqual(float(np.median(filled[:, :20])), 4, delta=0.3)

    def test_rates_per_hour_and_smoothing(self):
        a = np.stack([blobs(4)] * 3)
        m = motion.Motion()
        m.update(a, np.stack([motion._shift(x, 2, 3) for x in a]), 15)
        self.assertAlmostEqual(float(np.median(m.dy)), 8, delta=0.3)      # 2 cells in 15 minutes
        self.assertAlmostEqual(float(np.median(m.dx)), 12, delta=0.3)
        m.update(a, a, 15)                                                # standing still: only part of the way back
        self.assertAlmostEqual(float(np.median(m.dx)), 12 * motion.KEEP, delta=0.3)

    def test_document(self):
        m = motion.Motion()
        a = np.stack([blobs(5)] * 3)
        m.update(a, np.stack([motion._shift(x, 1, 1) for x in a]), 10)
        d = m.doc(goes.Grid())
        self.assertEqual((d["nx"], d["ny"]), (70, 35))
        self.assertEqual(d["west"], round(goes.Grid().west + 0.5, 4))
        dx = np.frombuffer(base64.b64decode(d["dx"]), np.int8).reshape(3, 35, 70)
        self.assertEqual(int(np.median(dx)), 12)                          # 6 cells an hour, in half-cell units

    def test_fields(self):
        cloud = np.zeros((cloud3d.NZ, 4, 4), np.uint8)
        dbz = np.zeros_like(cloud)
        cloud[1, 0, 0] = 100                                 # 1 km: low
        cloud[:, 3, 3] = 255                                 # no satellite data: clear
        dbz[16, 1, 1] = 50                                   # 8.5 km: high, heavy
        f = motion.fields(cloud, dbz, cloud3d.Z0, cloud3d.DZ)
        self.assertGreater(f[0, 0, 0], 0)
        self.assertEqual(f[1, 0, 0], 0)
        self.assertEqual(f[2, 1, 1], 255)
        self.assertEqual(f[:, 3, 3].max(), 0)


GRID = goes.Grid(north=40.0, west=-100.0, step=0.1, ny=20, nx=20)


def volume(minute, shift=0):
    cloud = np.zeros((cloud3d.NZ, GRID.ny, GRID.nx), np.uint8)
    cloud[2:8, 5:10, 5 + shift:10 + shift] = 80
    t = datetime(2026, 12, 25, 18, 0, tzinfo=timezone.utc) + timedelta(minutes=minute)
    meta = {"time": cloud3d._iso(t), "radar_time": None, "airports": 0, "attribution": "test"}
    return cloud3d.Volume(cloud, np.zeros_like(cloud), GRID, meta)


class FakeStore:
    def __init__(self):
        self.objects = {}

    def put(self, key, data, content_type=None, **opts):
        self.objects[key] = data
        self.opts = getattr(self, "opts", {})
        self.opts[key] = opts

    def get(self, key):
        return self.objects[key]

    def delete(self, key):
        self.objects.pop(key, None)

    def list(self, prefix=""):
        return [k for k in self.objects if k.startswith(prefix)]


class Loop(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 25, 18, 30, tzinfo=timezone.utc).timestamp()
        self.real_time = cloud3d.time.time
        cloud3d.time.time = lambda: self.now

    def tearDown(self):
        cloud3d.time.time = self.real_time

    def test_keeps_eight_hours_in_order(self):
        self.assertEqual(cloud3d.HISTORY_S, 8 * 3600)
        c = cloud3d.Cloud3D(grid=GRID)
        for m in (20, 0, 10, 25):
            c.add(volume(m))
        self.assertEqual(list(c.frames), ["20261225T1800Z", "20261225T1810Z", "20261225T1820Z", "20261225T1825Z"])
        self.now += cloud3d.HISTORY_S - 15 * 60                # 02:15: 18:00 and 18:10 are past eight hours
        c.add(volume(cloud3d.HISTORY_S // 60 + 10))
        self.assertEqual(list(c.frames)[0], "20261225T1820Z")
        self.assertIsNone(c.frame("20261225T1800Z"))
        self.assertIsNotNone(c.frame("20261225T1820Z"))

    def test_old_pictures_let_go_of_motion_inputs(self):
        c = cloud3d.Cloud3D(grid=GRID)
        c.add(volume(0))
        old = c.frames["20261225T1800Z"]
        self.assertIsNotNone(old._fields)
        self.now += 2 * 3600
        c.add(volume(150))
        self.assertIsNone(old._fields)                          # more than an hour old: let go
        self.assertIsNotNone(c.frames["20261225T2030Z"]._fields)
        f = old.fields                                          # and rebuilt if anything asks
        self.assertEqual(f.shape, (3, GRID.ny, GRID.nx))
        restored = cloud3d.Frame(us=old.us)
        self.assertIsNone(restored._fields)                     # a restored picture reads only its header
        self.assertEqual(restored.time, old.time)
        np.testing.assert_array_equal(restored.fields, f)

    def test_same_time_replaced(self):
        c = cloud3d.Cloud3D(grid=GRID)
        c.add(volume(0))
        v = volume(0)
        v.meta["radar_time"] = "2026-12-25T18:00:00Z"
        c.add(cloud3d.Volume(v.cloud, v.dbz, GRID, v.meta))
        self.assertEqual(len(c.frames), 1)
        self.assertTrue(c.frames["20261225T1800Z"].radar)

    def test_motion_from_frames_15_minutes_apart(self):
        c = cloud3d.Cloud3D(grid=GRID)
        c.add(volume(0))
        c.add(volume(15, shift=3))
        self.assertIsNotNone(c.motion.dx)
        self.assertEqual(c.motion.time, c.frames["20261225T1815Z"].time)

    def test_frames_document(self):
        c = cloud3d.Cloud3D(grid=GRID)
        c.add(volume(0))
        d = c.frames_doc()
        self.assertEqual(d["frames"], [{"id": "20261225T1800Z", "time": "2026-12-25T18:00:00Z", "radar": False}])
        self.assertIsNone(d["motion"])
        self.assertEqual(d["forecast_min"], cloud3d.FORECAST_MIN)

    def test_published_and_restored(self):
        import publish
        store = FakeStore()
        pub = publish.Publisher(store)
        c = cloud3d.Cloud3D(grid=GRID, publisher=pub)
        for m in (0, 15):
            c.add(volume(m, shift=m // 5))
        while (job := pub.take(block=False)):
            pub.send(*job)
        self.assertEqual(sorted(store.objects), ["msclo/clouds-us.bin.gz", "msclo/frames.json", "msclo/frames/20261225T1800Z.bin.gz", "msclo/frames/20261225T1815Z.bin.gz"])
        self.assertEqual(store.objects["msclo/clouds-us.bin.gz"], c.frames["20261225T1815Z"].us)
        doc = json.loads(gzip.decompress(store.objects["msclo/frames.json"]))
        self.assertEqual([f["id"] for f in doc["frames"]], ["20261225T1800Z", "20261225T1815Z"])
        self.assertIsNotNone(doc["motion"])
        self.assertEqual(store.opts["msclo/frames/20261225T1800Z.bin.gz"]["cache_control"], "public, max-age=86400, immutable")
        self.assertTrue(store.opts["msclo/frames.json"]["public"])
        store.put("msclo/frames/20261225T0900Z.bin.gz", c.frames["20261225T1800Z"].us)    # too old: cleared out
        fresh = cloud3d.Cloud3D(grid=GRID, publisher=publish.Publisher(store))
        self.assertEqual(fresh.restore(), 2)
        self.assertEqual(list(fresh.frames), ["20261225T1800Z", "20261225T1815Z"])
        self.assertNotIn("msclo/frames/20261225T0900Z.bin.gz", store.objects)
        self.assertEqual(fresh.frames["20261225T1815Z"].us, c.frames["20261225T1815Z"].us)
        np.testing.assert_array_equal(fresh.frames["20261225T1815Z"].fields, c.frames["20261225T1815Z"].fields)
        self.assertIsNotNone(fresh.motion.dx)

    def test_old_pictures_are_read_back_from_object_storage(self):
        import publish
        store = FakeStore()
        pub = publish.Publisher(store)
        c = cloud3d.Cloud3D(grid=GRID, publisher=pub)

        def upload():
            while (job := pub.take(block=False)):
                pub.send(*job)

        c.add(volume(0))
        old, answer = c.frames["20261225T1800Z"], c.frames["20261225T1800Z"].us
        self.now += 2 * 3600
        c.add(volume(150))
        self.assertIsNotNone(old._us)                           # not uploaded yet, so it's the only copy
        upload()
        c.add(volume(155))
        self.assertIsNone(old._us)
        self.assertIsNotNone(c.frames["20261225T2030Z"]._us)    # recent ones stay
        self.assertEqual(c.frame("20261225T1800Z"), answer)
        self.assertEqual(old.fields.shape, (3, GRID.ny, GRID.nx))
        upload()

        fresh = cloud3d.Cloud3D(grid=GRID, publisher=publish.Publisher(store))
        self.assertEqual(fresh.restore(), 3)
        self.assertIsNone(fresh.frames["20261225T1800Z"]._us)
        self.assertEqual(fresh.frame("20261225T1800Z"), answer)

        del store.objects["msclo/frames/20261225T1800Z.bin.gz"]
        self.assertIsNone(fresh.frame("20261225T1800Z"))        # storage didn't answer: no picture, no crash

    def test_a_failed_upload_keeps_the_picture(self):
        import publish

        class Down(FakeStore):
            def put(self, *a, **k):
                raise OSError("down")

        pub = publish.Publisher(Down())
        c = cloud3d.Cloud3D(grid=GRID, publisher=pub)
        c.add(volume(0))
        while (job := pub.take(block=False)):
            with self.assertRaises(OSError):
                pub.send(*job)
        self.now += 2 * 3600
        c.add(volume(150))
        self.assertIsNotNone(c.frame("20261225T1800Z"))

    def test_only_the_newest_copy_is_sent(self):
        import publish
        pub = publish.Publisher(FakeStore())
        for i in range(3):
            pub.frames({"n": i})
        pub.storms(b"x")
        key, job = pub.take(block=False)
        self.assertEqual(key, "frames.json")
        self.assertEqual(json.loads(gzip.decompress(job[1])), {"n": 2})
        self.assertEqual(pub.take(block=False)[0], "storms-us.bin.gz")
        self.assertIsNone(pub.take(block=False))


class Signing(unittest.TestCase):
    """AWS's published Signature Version 4 examples (S3 documentation, "Examples: Signature Calculations")."""

    def setUp(self):
        self.s = objstore.Store("https://examplebucket.s3.amazonaws.com", "x", "AKIAIOSFODNN7EXAMPLE",
                                "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", region="us-east-1")
        self.when = datetime(2013, 5, 24, tzinfo=timezone.utc)

    def sig(self, query):
        return self.s._sign("GET", "/", query, hashlib.sha256(b"").hexdigest(), self.when)["Authorization"].split("Signature=")[1]

    def test_lifecycle(self):
        self.assertEqual(self.sig("lifecycle="), "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543")

    def test_list(self):
        self.assertEqual(self.sig("max-keys=2&prefix=J"), "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7")

    def test_settings(self):
        self.assertIsNone(objstore.Store.from_env({"MSCLO_S3_BUCKET": "b"}))
        s = objstore.Store.from_env({"MSCLO_S3_ENDPOINT": "https://us-east-1.linodeobjects.com", "MSCLO_S3_BUCKET": "b",
                                     "MSCLO_S3_ACCESS_KEY": "a", "MSCLO_S3_SECRET_KEY": "s"})
        self.assertEqual((s.host, s.region, s.bucket), ("us-east-1.linodeobjects.com", "us-east-1", "b"))
        self.assertEqual(s.public_url("msclo/frames.json"), "https://b.us-east-1.linodeobjects.com/msclo/frames.json")
        with self.assertRaises(ValueError):
            objstore.Store("http://us-east-1.linodeobjects.com", "b", "a", "s")


class Routes(unittest.TestCase):
    def test_frames_and_one_frame(self):
        import feed_server
        from http.server import ThreadingHTTPServer
        v = volume(0)

        class Fake:
            def frames_doc(self):
                return {"frames": [{"id": "20261225T1800Z", "time": "2026-12-25T18:00:00Z", "radar": False}], "motion": None}

            def frame(self, key):
                return v.us if key == "20261225T1800Z" else None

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
            with urllib.request.urlopen(base + "/v2/clouds/us/frames") as r:
                self.assertEqual(json.loads(r.read())["frames"][0]["id"], "20261225T1800Z")
            with urllib.request.urlopen(base + "/v2/clouds/us/at/20261225T1800Z") as r:
                self.assertEqual(r.headers["Cache-Control"], "public, max-age=86400")
                head, _, _ = cloud3d.unpack(r.read())
                self.assertEqual(head["time"], "2026-12-25T18:00:00Z")
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(base + "/v2/clouds/us/at/20261225T1700Z")
            self.assertEqual(e.exception.code, 404)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
