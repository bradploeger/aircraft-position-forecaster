import gzip, io, json, struct, threading, time, urllib.error, urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from types import SimpleNamespace as NS

import numpy as np
import pytest
from PIL import Image

import aloft, area, cloud3d, feed_server, goes, maps, motion, point, storms
from test_maps import at, decode, obs

LAT, LON, KM_FT = 39.0, -105.0, 3280.84


def station(sid, lat, lon, vis, now, wx=""):
    return dict(obs(lat, lon, 10.0), id=sid, t=int(now - 600), vis_mi=vis, wx=wx, sky=0, gust_kt=None)


class Reports:
    def __init__(self, surface=(), sky=()):
        self.surface, self.loaded, self.reports = list(surface), time.time(), list(sky)

    def near(self, lat, lon, nm):
        return [r for r in self.reports if point._dist_nm(lat, lon, r["lat"], r["lon"]) <= nm]


def scan(echoes):
    """A radar scan with {km: dBZ} at the point, one 0.01 degree cell of it, and nothing elsewhere."""
    s = storms.Scan.__new__(storms.Scan)
    s.time, s.north, s.west, s.step, s.shape = datetime.now(timezone.utc), 41.995, -107.995, 0.01, (600, 600)
    s.levels = []
    for km in storms.LEVELS:
        a = np.zeros(s.shape, np.uint8)
        a[round((s.north - LAT) / 0.01), round((LON - s.west) / 0.01)] = echoes.get(km, 0)
        s.levels.append(storms.tiles(a))
    s.seen = np.ones((60, 60), bool)
    return s


def volume(column):
    g = goes.Grid()
    cloud = np.zeros((28, g.ny, g.nx), np.uint8)
    for k, pct in column.items():
        cloud[k] = pct
    return NS(cloud=cloud, grid=g, meta={"time": "2026-12-27T19:21:18Z"})


def test_the_area_reaches_past_the_borders():
    for lat, lon in ((43.6, -79.4), (45.5, -73.6), (49.3, -123.1), (51.0, -114.1), (52.1, -106.7), (44.6, -63.6), (25.7, -100.3), (28.6, -106.1)):
        assert area.inside(lat, lon)        # Toronto, Montreal, Vancouver, Calgary, Saskatoon, Halifax, Monterrey, Chihuahua
        assert point.report(lat, lon) is not None
    assert point.report(53.5, -113.5) is None and point.report(19.4, -99.1) is None          # Edmonton, Mexico City
    g = maps.FINE
    assert maps.load_elevation().shape == (g.ny, g.nx) and (g.north, g.west) == (area.NORTH, area.WEST)
    assert abs(maps.load_elevation()[round((g.north - 51.0) / g.step), round((-114.1 - g.west) / g.step)] - 1.07) < 0.1      # Calgary, km


def test_no_radar_is_not_no_rain():
    s = scan({})
    assert point.radar(LAT, LON, s, 5000, 60)["precip"] == "none"
    s.seen[:] = False
    assert point.radar(LAT, LON, s, 5000, 60) is None


def test_radar_reach_is_read_from_the_mosaic():
    # 250 x 500 cells: radar everywhere but the western half, one echo; -999 is no radar and -99 is no echo
    v = np.full((250, 500), -99, np.int32)
    v[:, :250] = -999
    v[5, 455] = 40
    png = io.BytesIO()
    Image.fromarray((v + 999).astype(np.uint16)).save(png, "PNG")
    sec = lambda n, body: struct.pack(">IB", 5 + len(body), n) + body
    grid = bytearray(67)
    struct.pack_into(">II", grid, 25, 500, 250); struct.pack_into(">II", grid, 41, 54995000, 230005000); struct.pack_into(">I", grid, 58, 10000)
    pack = struct.pack(">IHfHHB", v.size, 41, -999.0, 0, 0, 16)
    data = gzip.compress(b"GRIB" + bytes(12) + sec(3, bytes(grid)) + sec(5, pack) + sec(6, b"\xff") + sec(7, png.getvalue()) + b"7777")
    seen = []
    a, north, west, step = storms.decode(data, seen)
    assert a[5, 455] == 40 and a.max() == 40 and np.count_nonzero(a) == 1
    assert seen[0].shape == (25, 50) and not seen[0][:, :25].any() and seen[0][:, 25:].all()
    assert np.array_equal(storms.decode(data)[0], a)


def test_visibility_map_is_the_nearest_stations_report():
    now = time.time()
    far = [station(f"K{k:03d}", 30 + k * 0.05, -80, 10, now) for k in range(60)]
    o = far + [station("KFOG", 39.0, -100.0, 0.25, now), station("KCLR", 39.0, -99.0, 10, now)]
    h, v = decode(maps.build(o, now, None)["visibility"])
    assert h["units"] == "mi" and "May be incorrect" in h["notice"]
    assert at(h, v, 39.0, -99.6) == 0.25 and at(h, v, 39.0, -99.4) == 10      # a sharp edge halfway, not a blend
    assert np.isnan(at(h, v, 48.0, -120.0))                                   # nobody within reach


def test_visibility_uses_the_nearest_fresh_report():
    now = time.time()
    old = dict(station("KOLD", LAT, LON, 1, now), t=int(now - 3 * 3600))
    c = Reports([old, station("KNEW", 39.2, LON, 3, now, "BR"), station("KFAR", 39.6, LON, 10, now)])
    s = point.report(LAT, LON, c, now=now)["surface"]
    assert s["visibility_mi"] == 3 and s["visibility_from"]["id"] == "KNEW" and abs(s["visibility_from"]["nm"] - 12) < 0.1
    assert s["visibility_from"]["wx"] == "BR"


def test_bilinear():
    a = np.array([[0.0, 10.0], [20.0, np.nan]])
    assert point.bilinear(a, 40, -100, 1, 40, -99.5) == 5
    assert point.bilinear(a, 40, -100, 1, 39.0, -99.5) == 20                  # the blank cell is left out
    assert np.isnan(point.bilinear(a, 40, -100, 1, 39.0, -99.0)) and np.isnan(point.bilinear(a, 40, -100, 1, 45, -99))


def test_wind_directions():
    assert point.wind(0, -10) == {"kt": 10, "dir": 360}                       # blowing south: a north wind
    assert point.wind(10, 0)["dir"] == 270 and point.wind(0.1, 0.1) == {"kt": 0}


def test_radar_at_each_height_above_the_ground():
    r = point.radar(LAT, LON, scan({1.0: 60, 2.0: 32, 3.0: 45, 8.0: 20}), 5000, 60)
    p = r["profile"]
    assert p[0]["ft_msl"] == 6600 and p[0]["ft_agl"] == 1600 and p[0]["dbz"] == 32     # 1 km is under the ground
    assert all(abs(q["ft_msl"] - q["ft_agl"] - 5000) <= 100 for q in p) and p[-1]["ft_msl"] == 62300
    assert r["max_dbz"] == 45 and r["echo_top_ft_msl"] == 26200 and r["precip"] == "heavy rain"
    assert point.radar(LAT, LON, scan({2.0: 32}), 5000, 20)["precip"] == "moderate snow"
    assert point.radar(LAT, LON, scan({6.0: 35}), 5000, 60)["precip"] == "aloft"
    assert point.radar(LAT, LON, scan({}), 5000, 60)["precip"] == "none"
    assert point.radar(LAT, LON, scan({2.5: 30}), 5000, 60)["precip"] == "moderate rain"    # the beam misses the lowest height
    assert point.radar(20.0, LON, scan({}), 0) is None


def test_sky_layers_start_at_the_ground():
    k = point.sky(LAT, LON, volume({1: 100, 9: 40, 10: 40, 15: 100}), round(2 * KM_FT))
    assert [l["cover"] for l in k["layers"]] == ["SCT", "OVC"] and k["cover_pct"] == 100
    assert k["layers"][0]["base_ft_msl"] == 15600 and k["layers"][0]["top_ft_msl"] == 18900
    assert k["ceiling_ft_agl"] == k["layers"][1]["base_ft_agl"] == 18900
    assert point.sky(LAT, LON, volume({k: 255 for k in range(28)}), 0) is None


def test_ceiling_is_the_nearest_stations():
    def ceiling(layers, column, lat=39.1):
        c = Reports(sky=[{"id": "KAAA", "lat": lat, "lon": LON, "elev_ft": 0, "t": 1, "layers": layers}])
        return point.sky(LAT, LON, volume(column), 0, c)["ceiling_ft_agl"]
    assert ceiling([["FEW", 500], ["OVC", 900]], {3: 100}) == 900
    assert ceiling([], {3: 100}) is None                    # it looked, and there's none that low
    assert ceiling([], {3: 100, 15: 100}) == 25400          # higher than it can see
    assert ceiling([["OVC", 900]], {3: 100}, lat=41) == 5700     # too far away to say


def test_winds_aloft_leave_out_levels_under_the_ground():
    ny, nx = 105, 237
    f = {(var, mb): np.full((ny, nx), v) for mb in aloft.LEVELS_MB for var, v in (("UGRD", 10.0), ("VGRD", 0.0), ("TMP", 253.15))}
    t = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
    w = point.winds(LAT, LON, gzip.compress(aloft.pack(f, t, t)), 9900)["levels"]
    assert [l["mb"] for l in w] == [500, 300, 250, 200]
    assert w[0]["dir"] == 270 and abs(w[0]["kt"] - 19.4) <= 1 and w[0]["temp_c"] == -20 and w[0]["ft_agl"] == 8400


def test_report_says_what_is_missing_and_that_it_may_be_wrong():
    now = time.time()
    c = Reports([station("KAAA", LAT, LON, 0.5, now)])
    st = NS(current=lambda: None, error=False)
    d = point.report(LAT, LON, c, storms=st, cloud3d=NS(current=lambda: None, error=True), now=now)
    assert d["missing"] == ["sky", "radar", "aloft", "forecast", "rainfall", "vapor"] and d["loading"] == ["radar"]
    assert "extrapolated" in d["notice"] and "May be incorrect" in d["notice"]
    assert d["summary"] == "Visibility 0.5 miles."
    assert point.report(60.0, LON, c) is None


def test_rainfall_is_in_the_report():
    now = time.time()
    got = {"rain_24h_in": 0.42, "radar_24h_in": 0.37, "mostly_snow": False, "from": int(now) - 90000, "time": int(now) - 3600}
    d = point.report(LAT, LON, Reports([station("KAAA", LAT, LON, 5, now)]), rainfall=NS(at=lambda lat, lon: got), now=now)
    assert d["rainfall"] == got and "rainfall" not in d["missing"] and d["category"]["rainfall"]["surface"]["mm"] == 10.7


@pytest.fixture
def server(tmp_path):
    h = feed_server.Handler
    saved = {k: getattr(h, k) for k in ("feed", "clouds", "maps", "cloud3d", "storms", "aloft", "forecast", "counter")}
    h.feed = feed_server.Feed(str(tmp_path / "feed.npz"))
    h.cloud3d = h.storms = h.maps = h.aloft = h.forecast = h.clouds = h.counter = None
    srv = ThreadingHTTPServer(("127.0.0.1", 0), h)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield h, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    for k, v in saved.items():
        setattr(h, k, v)


def test_endpoint(server):
    h, base = server

    def get(path):
        try:
            with urllib.request.urlopen(base + path) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
    assert get("/v2/weather/39/-105")[0] == 503                               # nothing has arrived yet
    h.clouds = Reports([station("KAAA", LAT, LON, 2, time.time())])
    code, d = get("/v2/weather/39.0412/-105.0388")                            # works with no traffic feed
    assert code == 200 and (d["lat"], d["lon"]) == (39.0, -105.0) and "39.0412" not in json.dumps(d)
    assert get("/v2/weather/99/-105")[0] == 400 and get("/v2/weather/60/-105")[0] == 404


def moving(dy, dx):
    m = motion.Motion()
    rows, cols = motion.centres(goes.Grid().ny, goes.Grid().nx)
    m.dy, m.dx = (np.full((3, len(rows), len(cols)), float(v)) for v in (dy, dx))
    return m


def test_clouds_are_carried_to_now():
    g = goes.Grid()
    t = datetime(2026, 12, 27, 18, tzinfo=timezone.utc)
    cloud = np.zeros((cloud3d.NZ, g.ny, g.nx), np.uint8)
    j, i = round((g.north - LAT) / g.step), round((LON - g.west) / g.step)
    cloud[8, j - 1:j + 2, i - 5:i - 2] = 100                                            # a cloud 0.4 degree to the west
    vol = NS(cloud=cloud, grid=g, time=t, meta={"time": "2026-12-27T18:00:00Z"})
    now = t.timestamp() + 900
    assert point.sky(LAT, LON, vol, 0)["cover_pct"] == 0
    east = moving(0, 16)                                                                # cells an hour: 4 in 15 minutes
    s = point.sky(LAT, LON, vol, 0, None, east, now)
    assert s["cover_pct"] == 100 and s["carried_min"] == 15
    assert point.sky(LAT, LON, vol, 0, None, moving(0, -16), now)["cover_pct"] == 0
    assert point.sky(LAT, LON, vol, 0, None, motion.Motion(), now)["carried_min"] == 0   # no motion measured yet
    ahead = point.cover_ahead(LAT, LON, vol, 0, east, t.timestamp())
    assert round(ahead(0.25)) == 100 and ahead(1) == 0
    cloud[:, :, i - 6:i - 2] = 255                                                      # no data upstream: what's overhead stands
    assert point.sky(LAT, LON, vol, 0, None, east, now)["cover_pct"] == 0


def test_motion_at_a_point_and_height():
    g, m = goes.Grid(), moving(2, 4)
    m.dx[2] = 10
    assert m.rate_at(g, LAT, LON, 1.0) == (2, 4)
    assert np.allclose(m.rate_at(g, LAT, LON, 7.0), (2, 7)) and np.allclose(m.rate_at(g, g.north, g.west, 13), (2, 10))
    assert motion.Motion().rate_at(g, LAT, LON, 1.0) is None


def test_density_altitude():
    pa = point.pressure_altitude(5430, 30.12)
    assert round(pa) == 5254                                                    # each inch of pressure is worth about 1,000 ft
    assert abs(point.density_altitude(pa, 15 - pa * 0.0019812) - pa) < 0.1      # a standard day
    assert point.density_altitude(pa, 35) > 8500
    assert 100 < point.density_altitude(pa, 35, 15) - point.density_altitude(pa, 35) < 400      # damp air is thinner
    for ft, inhg, c, want in ((5430, 29.92, 35, 8848), (0, 30.7, -30, -6837)):  # the same as Brad's E6B, bradploeger.com/tools/e6b
        assert abs(point.density_altitude(point.pressure_altitude(ft, inhg), c) - want) < 1
