import gzip, io, json, math, struct, urllib.error

import numpy as np
import pytest

import rainfall
from rainfall import GRID

HOUR = 1798394400               # 2026-12-27 18:00Z


def grib(values):
    """An MRMS-style file: values (mm, or flags) on the whole mosaic."""
    from PIL import Image
    png = io.BytesIO()
    Image.fromarray(np.rint((values + 3) * 10).astype(np.uint16)).save(png, "PNG", compress_level=1)
    grid = bytearray(72)
    struct.pack_into(">IB", grid, 0, 72, 3)
    struct.pack_into(">II", grid, 30, 7000, 3500)
    pack = struct.pack(">IB", 21, 5) + struct.pack(">IHfHHB", 0, 41, -30.0, 0, 1, 16) + b"\0"
    data = png.getvalue()
    return gzip.compress(b"GRIB" + b"\0" * 12 + bytes(grid) + pack + struct.pack(">IB", 5 + len(data), 7) + data + b"7777", 1)


def netcdf(rows):
    """A NetCDF classic file like MADIS's: one record per (id, name, provider, lat, lon, time, count, hourly)."""
    u = lambda n: struct.pack(">i", n)
    name = lambda s: u(len(s)) + s.encode() + b"\0" * (-len(s) % 4)
    dims = [("recNum", 0), ("id", 8), ("name", 20)]
    cols = [("stationId", 2, [0, 1], 8), ("stationName", 2, [0, 2], 20), ("dataProvider", 2, [0, 1], 8), ("latitude", 5, [0], 4), ("longitude", 5, [0], 4),
            ("observationTime", 6, [0], 8), ("precipAccum", 5, [0], 4), ("extra", 5, [0], 4), ("precip1hr", 5, [0], 4)]
    note = name("units") + u(2) + u(3) + b"mm.\0"

    def head(start):
        h, at = b"CDF\1" + u(len(rows)) + u(10) + u(len(dims)) + b"".join(name(n) + u(s) for n, s in dims) + u(0) + u(0) + u(11) + u(len(cols)), start
        for n, t, d, size in cols:
            h += name(n) + u(len(d)) + b"".join(map(u, d)) + u(12) + u(1) + note + u(t) + u(size) + u(at)
            at += size
        return h
    body = b"".join(struct.pack(">8s20s8sffdfff", i.encode(), n.encode(), p.encode(), la, lo, t, c, 0, a) for i, n, p, la, lo, t, c, a in rows)
    return gzip.compress(head(len(head(0))) + body)


MISSING = 3.4e38


def test_gauge_hour_keeps_the_first_reading_and_leaves_out_the_checking_networks():
    g = rainfall.gauge_hour(netcdf([
        ("B1", "CREEK", "SYNOPTIC", 34.0, -84.0, HOUR + 900, 12.0, MISSING), ("B1", "CREEK", "SYNOPTIC", 34.0, -84.0, HOUR, 11.0, MISSING),
        ("A1", "HILL", "SYNOPTIC", 35.0, -85.0, HOUR + 60, MISSING, 2.5), ("C1", "US CRN SITE", "SYNOPTIC", 35.0, -86.0, HOUR, 5.0, MISSING),
        ("D1", "SOMEONE", "CoCoRaHS", 35.0, -86.0, HOUR, 5.0, MISSING), ("E1", "LATE", "SYNOPTIC", 35.0, -86.0, HOUR + 3000, 5.0, MISSING),
        ("F1", "RIVER ONLY", "HADS", 35.0, -86.0, HOUR, MISSING, MISSING), ("G1", "ALASKA", "SYNOPTIC", 61.0, -150.0, HOUR, 5.0, MISSING)]), HOUR)
    assert g["id"].tolist() == [b"A1", b"B1"]
    assert math.isnan(g["count"][0]) and g["hour"][0] == 2.5
    assert g["count"][1] == 11.0 and math.isnan(g["hour"][1])


def test_a_gauge_file_cut_short_is_an_error():
    whole = gzip.decompress(netcdf([("A1", "HILL", "SYNOPTIC", 35.0, -85.0, HOUR, 1.0, 1.0)] * 5))
    with pytest.raises(ValueError):
        rainfall.gauge_hour(gzip.compress(whole[:-300]), HOUR)


def hours_of(**gauges):
    """gauge_hour() answers for 25 hours from {id: (counts, hourly)}."""
    ids = np.array(sorted(k.encode() for k in gauges))
    pick = lambda n, which: np.array([gauges[i.decode()][which][n] for i in ids], np.float32)
    return [{"id": ids, "lat": np.arange(len(ids)) + 30.0, "lon": np.zeros(len(ids)) - 90, "count": pick(n, 0), "hour": pick(n, 1)} for n in range(25)]


def test_day_totals():
    nan, up = [math.nan] * 25, [100 + n * 0.5 for n in range(25)]
    gaps = [v if n % 4 == 0 else math.nan for n, v in enumerate(up)]
    got = rainfall.day_totals(hours_of(
        a_counter=(up, nan), b_every_four_hours=(gaps, nan), c_reset=(up[:12] + up[:13], nan), d_no_start=([math.nan] + up[1:], nan),
        e_hourly=(nan, [9.0] + [1.0] * 24), f_hourly_gaps=(nan, [1.0, math.nan, math.nan] + [1.0] * 22), g_jump=(up[:20] + [v + 400 for v in up[20:]], nan),
        h_reset_but_hourly=(up[:12] + up[:13], [0.0] * 24 + [3.0])))
    assert dict(zip(got[0].tolist(), got[2].tolist())) == {30.0: 12.0, 31.0: 12.0, 34.0: 24.0, 37.0: 3.0}
    assert len(rainfall.day_totals([None] * 25)[0]) == 0


def test_radar_hour_averages_cells_and_splits_off_snow():
    v = np.zeros((3500, 7000))
    j, i = (np.array([40.0]), np.array([-100.0]))
    r, c = rainfall.cell_of(j, i)
    top, left = round((55 - GRID.north) / 0.01 - 2.5) + 5 * r[0], round((GRID.west + 130) / 0.01 - 2.5) + 5 * c[0]
    v[top:top + 5, left:left + 5] = 10
    v[top:top + 5, left + 5:left + 10] = -3                      # no radar there
    f = np.where(v > 0, 1.0, 0.0)
    f[top:top + 5, left:left + 2] = 3                           # snow in two fifths of the cell
    total, share = rainfall.add_up([rainfall.radar_hour(grib(v), grib(f))] * 5)
    assert total[r[0], c[0]] == pytest.approx(50, abs=0.5) and share[r[0], c[0]] == pytest.approx(0.4, abs=0.01)
    assert np.isnan(total[r[0], c[0] + 1]) and total[r[0], c[0] - 1] == 0
    assert np.nansum(total) == pytest.approx(50, abs=0.5)


def test_a_downpour_that_never_moves_is_clutter_and_one_that_does_is_rain():
    def hour(col):
        mm = np.full((GRID.ny, GRID.nx), 0.5, np.float32)
        mm[200:204, col:col + 4] = 12
        return rainfall._pack_mm(mm), rainfall._pack_mm(mm * 0)
    still, _ = rainfall.add_up([hour(300)] * 24)
    moving, _ = rainfall.add_up([hour(300 + 2 * n) for n in range(24)])
    assert still.max() == pytest.approx(12, abs=0.1)
    assert moving[201, 320] == pytest.approx(22 * 0.5 + 2 * 12, abs=0.1)


def network(n=400, seed=1):
    """Gauges over a few states, and rain that radar sees half of."""
    rng = np.random.default_rng(seed)
    lat, lon = rng.uniform(33, 37, n), rng.uniform(-90, -84, n)
    rain = 20 + 8 * np.sin(lat * 2) + 6 * np.cos(lon * 1.5)
    return lat, lon, rain, rain / 2


def test_correction_undoes_what_the_radar_gets_wrong():
    lat, lon, rain, radar = network()
    c = rainfall.Correction(lat[50:], lon[50:], rain[50:], radar[50:])
    got = np.array([c.at(lat[k:k + 1], lon[k:k + 1], radar[k:k + 1])[0] for k in range(50)])
    assert np.abs(got - rain[:50]).mean() < 0.05 * np.abs(radar[:50] - rain[:50]).mean()


def test_far_from_gauges_the_radar_stands():
    lat, lon, rain, radar = network()
    c = rainfall.Correction(lat, lon, rain, radar)
    assert c.at(np.array([47.0]), np.array([-120.0]), np.array([7.0]))[0] == 7.0
    few = rainfall.Correction(lat[:3], lon[:3], rain[:3], radar[:3])
    assert np.isfinite(few.at(lat[:3], lon[:3], radar[:3])).all()


def test_good_gauges_drops_stuck_frozen_and_wild_ones():
    lat, lon, rain, radar = network()
    gauge, snow = rain.copy(), np.zeros(len(rain))
    gauge[0], gauge[1], gauge[2] = 0, 400, rain[2] * 0.15
    snow[3:6] = 1
    gauge[3], gauge[4] = 0, rain[4] * 0.6                       # frozen shut; and one that lost some of the snow
    ok = rainfall.good_gauges(lat, lon, gauge, radar, snow)
    assert not ok[:4].any() and ok[4:].all()


def test_correct_goes_half_way_in_snow():
    lat, lon, rain, radar = network(1500)
    flat = np.full((GRID.ny, GRID.nx), 10.0, np.float32)
    flat[0] = np.nan
    j, i = rainfall.cell_of(np.array(35.0), np.array(-87.0))
    out, used, dropped = rainfall.correct(flat, np.zeros_like(flat), lat, lon, np.full(1500, 20.0))
    snow, _, _ = rainfall.correct(flat, np.ones_like(flat), lat, lon, np.full(1500, 20.0))
    assert (used, dropped) == (1500, 0) and out[j, i] == pytest.approx(20, abs=1)
    assert snow[j, i] == pytest.approx((out[j, i] + 10) / 2, abs=0.01)
    assert np.isnan(out[0]).all() and out[10, 10] == pytest.approx(10, abs=0.01)


def read(gz):
    b = gzip.decompress(gz)
    n = struct.unpack("<I", b[:4])[0]
    h = json.loads(b[4:4 + n])
    return h, np.array([np.nan if v is None else v for v in h["values"]])[np.frombuffer(b[4 + n:], np.uint8)].reshape(h["ny"], h["nx"])


def test_pack_is_fine_for_light_rain_and_reaches_the_heaviest():
    mm = np.zeros((GRID.ny, GRID.nx), np.float32)
    mm[0, :5] = [np.nan, 0.254, 25.4, 254, 5000]
    h, v = read(gzip.compress(rainfall.pack(mm, HOUR, 7000, 500)))
    assert np.isnan(v[0, 0]) and v[1, 0] == 0 and v[0, 1] == pytest.approx(0.01, abs=0.001)
    assert v[0, 2] == pytest.approx(1, rel=0.02) and v[0, 3] == pytest.approx(10, rel=0.02) and v[0, 4] > 35
    assert (h["from"], h["time"], h["stations"], h["units"]) == ("2026-12-26T18:00:00Z", "2026-12-27T18:00:00Z", 7000, "in")


def test_builds_from_downloads_then_only_fetches_the_new_hour(monkeypatch):
    monkeypatch.setattr(rainfall, "MIN_GAUGES", 100)
    lat, lon, _, _ = network(300)
    rain, flag, asked, gone = grib(np.full((3500, 7000), 1.0)), grib(np.ones((3500, 7000))), [], set()
    monkeypatch.setattr(rainfall, "radar_hour", lambda r, f, one=rainfall.radar_hour(rain, flag): one)      # decoding is slow, and tested above

    def get(url):
        asked.append(url)
        if any(g in url for g in gone):
            raise urllib.error.HTTPError(url, 404, "", {}, None)
        if "hydro" not in url:
            return b""
        hour = rainfall.datetime.strptime(url[-16:-3], "%Y%m%d_%H%M").replace(tzinfo=rainfall.timezone.utc).timestamp()
        return netcdf([(f"S{k}", "CREEK", "SYNOPTIC", lat[k], lon[k], hour, 50 + 2 * (hour - HOUR) / 3600, MISSING) for k in range(300)])

    r = rainfall.Rainfall(get=get)
    assert r.at(35.0, -87.0) is None
    assert r.build(HOUR + rainfall.READY_S)
    at = r.at(35.0, -87.0)
    assert at["radar_24h_in"] == pytest.approx(24 / 25.4, abs=0.01) and at["rain_24h_in"] == pytest.approx(48 / 25.4, abs=0.06)
    assert at["time"] == HOUR and not at["mostly_snow"] and set(r.gz) == set(rainfall.NAMES)
    assert len(asked) == 24 * 2 + 25

    asked.clear()
    assert r.build(HOUR + rainfall.READY_S + 600) and not asked
    gone.add("20261227_1900")                                   # the next hour's gauges are late: the maps stay as they were
    assert not r.build(HOUR + rainfall.READY_S + 3600) and r.when == HOUR and r.gz
    gone.clear()
    asked.clear()
    assert r.build(HOUR + rainfall.READY_S + 3700) and r.when == HOUR + 3600 and len(asked) == 1
    gone.add("20261228")                                        # nothing new for hours: taken down, not passed off as current
    assert not r.build(HOUR + 9 * 3600) and not r.gz and r.at(35.0, -87.0) is None


def test_only_the_heavy_work_holds_the_build_lock(monkeypatch):
    monkeypatch.setattr(rainfall, "MIN_GAUGES", 1)
    held, empty = {}, np.zeros((GRID.ny, GRID.nx), np.float32)

    def note(name, answer):
        return lambda *a: (held.setdefault(name, rainfall.BUILD._is_owned()), answer)[1]
    monkeypatch.setattr(rainfall, "radar_hour", note("radar_hour", b"r"))
    monkeypatch.setattr(rainfall, "gauge_hour", lambda *a: {})
    monkeypatch.setattr(rainfall, "day_totals", lambda hours: (np.zeros(5),) * 3)
    monkeypatch.setattr(rainfall, "add_up", note("add_up", (empty, empty)))
    monkeypatch.setattr(rainfall, "correct", note("correct", (empty, 5, 0)))
    assert rainfall.Rainfall(get=note("download", b"")).build(HOUR + rainfall.READY_S)
    assert held == {"download": False, "radar_hour": True, "add_up": True, "correct": True}


def test_usgs_past_records_become_a_days_rain():
    import csv, io, json, re
    from tools import score_rain

    def get(url):
        if "latest" in url:
            return json.dumps({"features": [{"properties": {"monitoring_location_id": s}, "geometry": {"coordinates": [-87.0, 35.0]}} for s in ("A", "B")]}).encode()
        start, end = (rainfall.datetime.fromisoformat(t).timestamp() for t in re.search(r"datetime=([^/]+)/([^&]+)", url).groups())
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["time_series_id", "monitoring_location_id", "time", "value"])
        for t in range(HOUR - 86400 + 900, HOUR + 1, 900):
            for station in ("A", "B"):
                if start <= t <= end and (station == "A" or t % 7200):              # B misses some of its readings
                    w.writerow([station + "1", station, rainfall.datetime.fromtimestamp(t, rainfall.timezone.utc).isoformat(), "0.01"])
        return out.getvalue().encode()
    lat, lon, mm = score_rain.usgs_day(get, HOUR)
    assert list(lat) == [35.0] and list(lon) == [-87.0] and mm == pytest.approx([96 * 0.254])


def test_the_server_serves_both_maps():
    import threading, urllib.request
    from http.server import ThreadingHTTPServer
    from types import SimpleNamespace
    import feed_server

    class H(feed_server.Handler):
        feed = SimpleNamespace(refresh=lambda: None)
        rainfall = SimpleNamespace(gz={"rain-24h": gzip.compress(b"corrected")})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_port}/v2/maps/us/"
        with urllib.request.urlopen(urllib.request.Request(url + "rain-24h", headers={"Accept-Encoding": "gzip"})) as r:
            assert gzip.decompress(r.read()) == b"corrected"
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(url + "rain-24h-radar")
        assert e.value.code == 503
    finally:
        srv.shutdown()
