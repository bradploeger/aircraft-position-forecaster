"""The status page: what the forecaster records, how MSCLO products are judged, the page and its routes. No network."""
import json, os, sys, tempfile, threading, unittest, urllib.error, urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import adsb_forecaster as af
import status

NOW = 1_798_305_240.0          # 17:14 UTC


class ForecasterStatus(unittest.TestCase):
    def setUp(self):
        self.t = NOW
        self.fc = af.Forecaster(clock=lambda: self.t)
        self.fc.demand_path = ""

    def test_counts_every_5_minutes_and_forgets_after_a_day(self):
        self.fc.tracks = {"a": af.Track("a", NOW, 40, -100, 30000, 400, 90),
                          "b": af.Track("b", NOW, 40, -100, 30000, 400, 90, src="swim")}
        for k in range(0, 3600, 60):
            self.fc.note_counts(NOW + k)
        self.assertEqual(len(self.fc.count_log), 12)
        self.assertEqual(self.fc.count_log[0][1:], (1, 1))
        self.fc.query_log.append((NOW, "box", True))
        self.fc.note_counts(NOW + 86400 + 61)
        self.assertEqual(len(self.fc.query_log), 0)
        self.assertGreater(self.fc.count_log[0][0], NOW)          # the first count, now over a day old, is gone

    def test_status_doc(self):
        self.fc.query_log.extend([(NOW - 30, "box", True), (NOW - 40, "box", False), (NOW - 3 * 3600, "circle", True),
                                  (NOW - 25 * 3600, "box", True)])          # over a day old: not counted
        self.fc.budget.limit, self.fc.budget.used = 1000, 3
        d = json.loads(json.dumps(self.fc.status_doc(NOW)))                 # it must be plain JSON
        q = d["queries"]
        self.assertEqual((q["day"], q["failed"], q["box"], q["circle"]), (3, 1, 2, 1))
        self.assertEqual(q["per_hour"][-1][1:], [1, 1])                     # this hour: 1 answered, 1 failed
        self.assertEqual(q["per_hour"][-4][1:], [1, 0])
        self.assertEqual(q["per_hour"][-1][0] % 3600, 0)
        self.assertEqual((q["today"], q["limit"], q["mode"]), (3, 1000, "box"))
        self.assertEqual(set(d["error_model"]), set(af.PHASES))
        self.assertEqual(d["error_model"]["cruise"]["5"], [None, 0])        # nothing learned yet
        self.assertEqual(d["error_dropped"]["cruise"], {"speed": 0, "sigma": 0})
        self.assertEqual(d["radar"]["cruise"]["equivalent_age_s"], af.SWIM_PREFER_S)

    def test_queries_are_logged_both_ways(self):
        self.fc.fetch_box = lambda: {"now": NOW * 1000, "ac": []}
        self.fc.budget.limit = 1000
        self.fc.step()
        self.assertEqual(list(self.fc.query_log), [(NOW, "box", True)])

    def test_logs_survive_a_restart(self):
        self.fc.query_log.append((NOW - 60, "box", True))
        self.fc.count_log.append((NOW - 60, 5000, 800))
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "positions.json")
            with open(path, "w") as f:
                json.dump({"generated": NOW, "aircraft": [], "state": self.fc.state()}, f)
            fc2 = af.Forecaster(clock=lambda: NOW)
            fc2.bootstrap(path)
        self.assertEqual(list(fc2.query_log), [(NOW - 60, "box", True)])
        self.assertEqual(list(fc2.count_log), [(NOW - 60, 5000, 800)])


class Products(unittest.TestCase):
    def test_states_and_build_counts(self):
        t = [NOW]
        data = {"fresh": {"stamp": 1, "data_time": NOW - 60, "size": 2048, "note": "n"}}
        prods = [
            status.Product("fresh", lambda: data["fresh"], 600),
            status.Product("old", lambda: {"stamp": 1, "data_time": NOW - 3600}, 600),
            status.Product("old, nobody watching", lambda: {"stamp": 1, "data_time": NOW - 3600, "wanted": NOW - 7200}, 600, on_demand_s=600),
            status.Product("never built, failing", lambda: {"stamp": None, "error": True}, 600),
            status.Product("starting", lambda: {"stamp": None}, 600),
            status.Product("off", lambda: None, 600),
            status.Product("broken", lambda: 1 / 0, 600),
        ]
        w = status.ProductWatch(prods, clock=lambda: t[0])
        w.check()
        data["fresh"] = dict(data["fresh"], stamp=2)
        t[0] += 30; w.check()
        t[0] += 30; w.check()                                       # unchanged: not another build
        rows = {r["name"]: r for r in w.doc()["products"]}
        self.assertEqual(rows["fresh"]["builds_24h"], 2)
        self.assertEqual(rows["old"]["builds_24h"], 1)
        self.assertEqual({k: r["state"] for k, r in rows.items()},
                         {"fresh": "ok", "old": "stale", "old, nobody watching": "idle", "never built, failing": "error",
                          "starting": "waiting", "off": "off", "broken": "error"})
        t[0] += 86400; w.check()
        self.assertEqual(w.doc()["products"][0]["builds_24h"], 0)

    def test_msclo_products_read_the_server_objects(self):
        from datetime import datetime, timezone
        h = NS(clouds=NS(loaded=NOW - 100, reports=[1, 2, 3]), sat=None, storms=None, cloud3d=None,
               maps=NS(built=NOW - 600, gz={"temp": b"xx", "wind": b"yyy"}),
               aloft=NS(have=(datetime(2026, 12, 26, 6, tzinfo=timezone.utc), 12), gz=b"z"), publisher=None)
        rows = {r["name"]: r for r in status.ProductWatch(status.msclo_products(h), clock=lambda: NOW).doc()["products"]}
        self.assertEqual(rows["Airport reports"]["note"], "3 airports")
        self.assertEqual(rows["Surface maps"]["size"], 5)
        self.assertEqual(rows["Satellite cloud layers"]["state"], "off")
        self.assertEqual(rows["Winds aloft"]["state"], "ok")                # 11 h after the 06Z run


class Requests(unittest.TestCase):
    def test_counts_by_type_and_hour_for_a_day(self):
        t = [NOW]
        c = status.RequestCounter(clock=lambda: t[0])
        for k in ("point", "point", "hex", "clouds-3d", "health"):
            c.add(k)
        t[0] += 3600
        c.add("box")
        d = c.doc()
        self.assertEqual(d["day"], {"point": 2, "hex": 1, "clouds-3d": 1, "health": 1, "box": 1})
        self.assertEqual(d["this_hour"], {"box": 1})
        self.assertEqual(d["groups"], {"traffic": 4, "msclo": 1, "other": 1})
        self.assertEqual(len(d["per_hour"]), 24)
        t[0] += 86400
        c.add("all")
        self.assertEqual(c.doc()["day"], {"all": 1})                       # the day before is gone
        self.assertEqual(len(c.hours), 1)

    def test_saved_and_loaded(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "requests.json")
            c = status.RequestCounter(path, clock=lambda: NOW)
            c.add("reg"); c.save()
            with open(path) as f:
                self.assertEqual(json.load(f), {str(int(NOW // 3600) * 3600): {"reg": 1}})   # nothing but counts
            c2 = status.RequestCounter(path, clock=lambda: NOW).load()
            self.assertEqual(c2.doc()["day"], {"reg": 1})
            self.assertEqual(status.RequestCounter(path, clock=lambda: NOW + 2 * 86400).load().doc()["day"], {})

    def test_request_types(self):
        import feed_server
        def kind(path):
            for rx, k in feed_server.ROUTES:
                m = rx.match(path)
                if m:
                    return feed_server.request_type(k, path, m)
        self.assertEqual(kind("/v2/point/40.6/-73.8/45"), "point")
        self.assertEqual(kind("/v2/lat/40.6/lon/-73.8/dist/45"), "circle")
        self.assertEqual(kind("/v2/box/40/41/-74/-73"), "box")
        self.assertEqual(kind("/v2/all"), "all")
        self.assertEqual((kind("/v2/hex/0123456789abcdef"), kind("/v2/id/0123456789abcdef")), ("hex", "hex"))
        self.assertEqual(kind("/v2/callsign/JBU1"), "callsign")
        self.assertEqual(kind("/v2/reg/N123"), "reg")
        self.assertEqual(kind("/v2/clouds/40.6/-73.8/70"), "clouds")
        self.assertEqual(kind("/v2/clouds/us"), "clouds-us")
        self.assertEqual(kind("/v2/clouds/3d/40.6/-73.8/100"), "clouds-3d")
        self.assertEqual(kind("/v2/clouds/us/frames"), "frames")
        self.assertEqual(kind("/v2/clouds/us/at/20261225T1931Z"), "frame")
        self.assertEqual(kind("/v2/storms/us"), "storms-us")
        self.assertEqual(kind("/v2/storms/40.6/-73.8/100"), "storms")
        self.assertEqual(kind("/v2/maps/us/temp"), "maps")
        self.assertEqual(kind("/v2/weather/40.6/-73.8"), "weather")
        self.assertEqual(kind("/status.css"), "status")
        for k in status.TRAFFIC_TYPES + status.MSCLO_TYPES + status.OTHER_TYPES:
            self.assertIn(k, status.TYPE_NAMES)


class Page(unittest.TestCase):
    def doc(self):
        fc = af.Forecaster(clock=lambda: NOW)
        fc.count_log.extend([(NOW - 3600 + 300 * k, 5000 + k, 700) for k in range(12)])
        fc.query_log.append((NOW - 30, "box", False))
        f = fc.status_doc(NOW); f["age_s"] = 10
        prods = [status.Product("<Radar>", lambda: {"stamp": 1, "data_time": NOW - 60, "note": "a & b"}, 600)]
        return status.status_doc(f, status.ProductWatch(prods, clock=lambda: NOW).doc(), 5100, 2.0, NOW)

    def test_page(self):
        page = status.render(self.doc())
        self.assertIn("Aircraft tracked, last 24 hours", page)
        self.assertIn("5,711 aircraft (5,011 ADS-B, 700 radar)", page)     # hover text
        self.assertIn("1 failed", page)
        self.assertIn("&lt;Radar&gt;", page)                               # escaped
        self.assertIn("a &amp; b", page)
        self.assertIn("Requests, last 24 hours", status.render(dict(self.doc(), requests=status.RequestCounter(clock=lambda: NOW).doc())))
        for banned in ("<script", "style=", "<style"):                     # MSCLO's CSP allows neither
            self.assertNotIn(banned, page)

    def test_page_without_the_forecaster(self):
        page = status.render(status.status_doc(None, None, 0, None, NOW))
        self.assertIn("status.json not found", page)

    def test_routes(self):
        import feed_server
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "status.json")
            with open(path, "w") as f:
                json.dump(self.doc()["forecaster"], f)
            h = feed_server.Handler
            h.cloud3d = h.storms = h.maps = h.aloft = h.clouds = h.sat = None   # other tests leave fakes here
            h.feed = feed_server.Feed(os.path.join(d, "feed.npz"))
            h.status_path = path
            h.watch = status.ProductWatch(status.msclo_products(h))
            h.counter = status.RequestCounter()
            srv = ThreadingHTTPServer(("127.0.0.1", 0), h)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                with urllib.request.urlopen(base + "/status") as r:
                    self.assertTrue(r.headers["Content-Type"].startswith("text/html"))
                    self.assertIn(b"Forecaster and MSCLO status", r.read())
                with urllib.request.urlopen(base + "/status.css") as r:
                    self.assertTrue(r.headers["Content-Type"].startswith("text/css"))
                for path in ("/nowhere", "/v2/clouds/us", "/health"):
                    try:
                        urllib.request.urlopen(base + path).read()
                    except urllib.error.HTTPError:
                        pass
                with urllib.request.urlopen(base + "/v2/status") as r:
                    doc = json.loads(r.read())
                    self.assertEqual(doc["requests"]["day"],
                                     {"status": 3, "unknown": 1, "clouds-us": 1, "health": 1})
                    self.assertEqual(doc["forecaster"]["aircraft"]["tracked"], 0)
                    self.assertIn("products", doc["msclo"])
            finally:
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
