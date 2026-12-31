"""Public ids: a salted hash, with a new salt at 4 am Eastern every day, and nothing else that says who an aircraft is. No network."""
import calendar, json, os, stat, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
import anon, feed_server
from test_ladd import HX, LISTED, OTHER
from test_layers import World

utc = lambda *a: calendar.timegm(a + (0, 0, 0))
PRIVATE, PHX = "N172SP", "a4d5e6"


class Salt(unittest.TestCase):
    def test_changes_at_4_am_eastern_summer_and_winter(self):
        for before, after in ((utc(2026, 12, 31, 8, 59), utc(2026, 12, 31, 9, 0)), (utc(2026, 7, 1, 7, 59), utc(2026, 7, 1, 8, 0)),
                              (utc(2026, 3, 8, 7, 59), utc(2026, 3, 8, 8, 0)), (utc(2026, 11, 1, 8, 59), utc(2026, 11, 1, 9, 0))):
            a = anon.Anonymizer(clock=lambda: before - 3600)
            first, salt = a.id("x"), a.salt
            v = a.roll(before)
            self.assertEqual((a.id("x"), a.version), (first, v))
            self.assertEqual(a.roll(after), v + 1)
            self.assertNotEqual((a.id("x"), a.salt), (first, salt))
            self.assertEqual(a.roll(after + 22 * 3600), v + 1)

    def test_kept_across_a_restart_and_overwritten_the_next_day(self):
        with tempfile.TemporaryDirectory() as d:
            p, now = os.path.join(d, "salt.json"), utc(2026, 12, 31, 12, 0)
            a = anon.Anonymizer(p, lambda: now)
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
            self.assertEqual(anon.Anonymizer(p, lambda: now + 3600).id("x"), a.id("x"))
            old = a.salt.hex()
            b = anon.Anonymizer(p, lambda: now + 86400)
            self.assertNotEqual(b.id("x"), a.id("x"))
            with open(p) as f:
                self.assertNotIn(old, f.read())
            with open(p, "w") as f:
                f.write("{broken")
            self.assertNotEqual(anon.Anonymizer(p, lambda: now + 86400).id("x"), b.id("x"))

    def test_call_signs(self):
        self.assertEqual([anon.public_call(*c) for c in (("dal1482 ", "N301DN"), ("BAW15K", None), ("N172SP", "N172SP"), ("N172SP", None), ("CGABC", "C-GABC"),
                                                         ("TFC", None), ("", None), (None, None), ("LVX123", "LV-X123"))],
                         ["DAL1482", "BAW15K"] + [None] * 7)

    def test_squawks(self):
        self.assertEqual([anon.public_squawk(s) for s in ("7700", "1200", "2214", None)], ["7700", None, None, None])


class Published(World):
    """What the server answers, from a forecaster with FAA data, a private aircraft and a listed one."""
    def fly(self, show=True):
        self.t = time.time() - 80
        self.fc.show_listed = show
        for k in range(4):
            self.t += 20
            self.adsb(HX[OTHER], "DAL1", self.lon(k), r=OTHER, squawk="2214", ownOp="SOME BANK TRUSTEE"); self.radar("DAL1", self.lon(k), hx=HX[OTHER])
            self.adsb(PHX, PRIVATE, self.lon(k), lat=40.05, r=PRIVATE, t="C172", squawk="7700", ownOp="JANE DOE", dbFlags=4); self.radar(PRIVATE, self.lon(k), lat=40.05)
            self.adsb(HX[LISTED], "EJA1", self.lon(k), lat=39.9, r=LISTED, t="GLF6", squawk="1200", ownOp="JOHN DOE", desc="GULFSTREAM")
            self.fc.merge_swim(self.t)
            self.write()

    def write(self):
        self.fc.write_feed(self.path("feed.npz"), self.t); self.L.write(self.path("layers.npz"), self.t)

    def serve(self):
        H = type("H", (feed_server.Handler,), {"feed": feed_server.Feed(self.path("feed.npz")), "tracks": feed_server.Tracks(self.path("layers.npz")), "cache": {}})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def get(path):
            try:
                with opener.open(f"http://127.0.0.1:{srv.server_port}{path}") as r:
                    return r.status, r.read().decode()
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode()
        return get

    def test_nothing_says_who_an_aircraft_is(self):
        self.fly()
        get = self.serve()
        pub = json.dumps(self.fc.public_doc(self.t, 0.0, self.fc.snapshot(self.t)))
        texts = [get(p)[1] for p in ("/v2/all?path=1", "/v2/point/40/-100/250", "/v2/traffic/all", "/v2/traffic/40/-100/250")] + [pub]
        for text in texts:
            self.assertIn("GLF6", text)                    # the type stays
            for word in (LISTED, OTHER, PRIVATE, HX[LISTED], HX[OTHER], PHX, "EJA1", "DOE", "TRUSTEE", "2214", "1200", "ladd", "pia", "ownOp", '"r"', '"reg"'):
                self.assertNotIn(word, text)
        ac = {a["t"]: a for a in json.loads(texts[0])["ac"]}
        self.assertEqual(len(ac), 3)
        self.assertEqual([ac[t].get("flight") for t in ("B738", "C172", "GLF6")], ["DAL1", None, None])
        self.assertEqual([ac[t].get("squawk") for t in ("B738", "C172", "GLF6")], [None, "7700", None])
        self.assertTrue(all(len(a["id"]) == 16 and a["hex"] == a["id"] for a in ac.values()))
        tr = json.loads(texts[2])
        links = {tr["links"][a["id"]]["faa"] for a in tr["adsb"] if a["id"] in tr["links"]}
        self.assertEqual(({f["id"] for f in tr["faa"]} - links, len(tr["faa"]), len(links)), (set(), 1, 2))   # the FAA's own record of a private one isn't sent

    def test_lookups(self):
        self.fly()
        get = self.serve()
        i = next(a["id"] for a in json.loads(get("/v2/all")[1])["ac"] if a["t"] == "C172")
        n = lambda path: json.loads(get(path)[1])["total"]
        self.assertEqual((n("/v2/id/" + i), n("/v2/hex/" + i.upper()), n("/v2/callsign/dal1")), (1, 1, 1))
        self.assertEqual([n(p) for p in ("/v2/hex/" + PHX, "/v2/hex/" + HX[LISTED], "/v2/callsign/" + PRIVATE, "/v2/callsign/EJA1")], [0] * 4)
        self.assertEqual({get("/v2/reg/" + r)[0] for r in (PRIVATE, LISTED, "N999ZZ")}, {410})

    def test_every_id_changes_with_the_salt_though_no_aircraft_reported(self):
        self.fly()
        get = self.serve()
        ids = lambda: ({a["id"] for a in json.loads(get("/v2/all")[1])["ac"]},
                       {x["id"] for k in ("faa", "adsb") for x in json.loads(get("/v2/traffic/all")[1])[k]} | set(json.loads(get("/v2/traffic/all")[1])["links"])
                       | {x["faa"] for x in json.loads(get("/v2/traffic/all")[1])["links"].values()})
        a = ids()
        self.fc.anon.day = "yesterday"
        self.write(); os.utime(self.path("feed.npz"), (1, 1)); os.utime(self.path("layers.npz"), (1, 1))
        b = ids()
        self.assertEqual([len(x) for x in a], [len(x) for x in b])
        self.assertFalse((a[0] | a[1]) & (b[0] | b[1]))

    def test_listed_aircraft_stay_out_while_the_switch_is_off(self):
        self.fly(show=False)
        self.assertNotIn("GLF6", self.serve()("/v2/all")[1])

    def test_files_from_before_are_never_served(self):
        self.fly()
        import numpy as np
        for name, key in (("feed.npz", "head"), ("layers.npz", "text")):
            with np.load(self.path(name)) as z:
                d = dict(z)
            doc = json.loads(d[key].tobytes())
            del (doc["head"] if key == "text" else doc)["anonymous"]
            d[key] = np.frombuffer(json.dumps(doc).encode(), np.uint8)
            np.savez(self.path(name), **d)
        get = self.serve()
        self.assertEqual((get("/v2/all")[0], get("/v2/traffic/all")[0]), (503, 503))


if __name__ == "__main__":
    unittest.main()
