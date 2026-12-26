"""The status page: what the forecaster records, how MSCLO products are judged, the page and its routes. No network."""
import json, os, sys, tempfile, threading, unittest, urllib.request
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
            h.feed = feed_server.Feed(os.path.join(d, "feed.npz"))
            h.status_path = path
            h.watch = status.ProductWatch(status.msclo_products(h))
            srv = ThreadingHTTPServer(("127.0.0.1", 0), h)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                with urllib.request.urlopen(base + "/status") as r:
                    self.assertTrue(r.headers["Content-Type"].startswith("text/html"))
                    self.assertIn(b"Forecaster and MSCLO status", r.read())
                with urllib.request.urlopen(base + "/status.css") as r:
                    self.assertTrue(r.headers["Content-Type"].startswith("text/css"))
                with urllib.request.urlopen(base + "/v2/status") as r:
                    doc = json.loads(r.read())
                    self.assertEqual(doc["forecaster"]["aircraft"]["tracked"], 0)
                    self.assertIn("products", doc["msclo"])
            finally:
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
