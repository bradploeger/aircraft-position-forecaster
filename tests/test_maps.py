import gzip, json, struct, time
from datetime import datetime, timezone

import numpy as np

import clouds, maps

HEAD = ("raw_text,station_id,observation_time,latitude,longitude,temp_c,dewpoint_c,wind_dir_degrees,wind_speed_kt,"
        "wind_gust_kt,visibility_statute_mi,altim_in_hg,sea_level_pressure_mb,corrected,auto,auto_station,"
        "maintenance_indicator_on,no_signal,lightning_sensor_off,freezing_rain_sensor_off,present_weather_sensor_off,"
        "wx_string,sky_cover,cloud_base_ft_agl,sky_cover,cloud_base_ft_agl,flight_category,three_hr_pressure_tendency_mb,"
        "maxT_c,minT_c,maxT24hr_c,minT24hr_c,precip_in,pcp3hr_in,pcp6hr_in,pcp24hr_in,snow_in,vert_vis_ft,metar_type,elevation_m")


def csv_text(rows, now):
    t = datetime.fromtimestamp(now - 600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = ["No errors", "No warnings", "1 ms", "data source=metars", f"{len(rows)} results", HEAD]
    for sid, lat, lon, tc, dc, wd, wk, al, el in rows:
        lines.append(f"{sid} CLR,{sid},{t},{lat},{lon},{tc},{dc},{wd},{wk},,10+,{al},,,,,,,,,,,CLR,,,,VFR,,,,,,,,,,,,METAR,{el}")
    return "\n".join(lines)


def obs(lat, lon, tc, el=100.0, dc=0.0, wd=180.0, wk=10.0, al=30.0):
    return {"lat": lat, "lon": lon, "temp_c": tc, "dew_c": dc, "wind_dir": wd, "wind_kt": wk, "altim_inhg": al, "elev_m": el, "vis_mi": 10.0}


def decode(b):
    n = struct.unpack("<I", b[:4])[0]
    h = json.loads(b[4:4 + n])
    d = np.frombuffer(b[4 + n:], np.uint8).reshape(len(h["planes"]), h["ny"], h["nx"]).astype(float)
    return h, np.where(d == h["no_data"], np.nan, (d - h["offset"]) * h["scale"])


def at(h, v, lat, lon, plane=0):
    return v[plane, round((h["north"] - lat) / h["step"]), round((lon - h["west"]) / h["step"])]


def test_surface_reads_each_reading():
    now = time.time()
    got = clouds.surface(csv_text([("KSTL", 38.75, -90.37, 5.0, -1.0, 270, 12, 30.01, 172),
                                   ("KVRB", 38.0, -91.0, 3.0, "", "VRB", 3, "", 200),
                                   ("EGLL", 51.47, -0.45, 8.0, 5, 200, 10, 29.9, 25)], now), now)
    assert len(got) == 2
    stl = next(o for o in got if o["lat"] == 38.75)
    assert (stl["temp_c"], stl["dew_c"], stl["wind_dir"], stl["wind_kt"], stl["altim_inhg"], stl["elev_m"]) == (5.0, -1.0, 270, 12, 30.01, 172)
    vrb = next(o for o in got if o["lat"] == 38.0)
    assert vrb["wind_dir"] is None and vrb["dew_c"] is None and vrb["altim_inhg"] is None


def test_surface_skips_old_reports():
    now = time.time()
    assert clouds.surface(csv_text([("KSTL", 38.75, -90.37, 5.0, 0, 0, 0, 30, 172)], now), now + 3 * 3600) == []


def test_spread_matches_an_airport_and_blanks_far_away():
    g = maps.spread(maps.COARSE, np.array([38.6]), np.array([-91.0]), np.array([50.0]))
    j, i = round((maps.COARSE.north - 38.6) / 0.2), round((-91 - maps.COARSE.west) / 0.2)
    assert abs(g[j, i] - 50) < 0.01 and np.isnan(g[0, 0])


def test_temperature_at_elevation_follows_the_airports_lapse_rate():
    # A ring of airports whose temperatures fall 8 C per km of height; a mountain in the middle with no airport
    rng = np.random.default_rng(1)
    lat, lon = 39 + rng.uniform(-1, 1, 80), -105 + rng.uniform(-1.3, 1.3, 80)
    z = rng.uniform(1.0, 2.5, 80)
    elev = np.full((maps.FINE.ny, maps.FINE.nx), 1.5)
    j, i = round((maps.FINE.north - 39) / 0.1), round((-105 - maps.FINE.west) / 0.1)
    elev[j, i] = 4.0
    t = maps.at_elevation(maps.FINE, elev, lat, lon, z, 20 - 8 * z, maps.LAPSE_C_KM, maps.LAPSE_LIMITS)
    assert abs(t[j, i] - (20 - 8 * 4.0)) < 1.5          # the measured lapse rate, not the standard one
    assert abs(t[j, i + 3] - (20 - 8 * 1.5)) < 1.0


def test_flat_airports_lean_on_the_standard_lapse_rate():
    lat, lon = np.array([39.0, 39.5, 38.5, 39.0]), np.array([-95.0, -95.0, -95.0, -94.4])
    z = np.full(4, 0.3)
    elev = np.full((maps.FINE.ny, maps.FINE.nx), 0.3)
    j, i = round((maps.FINE.north - 39) / 0.1), round((-95 - maps.FINE.west) / 0.1)
    elev[j, i] = 1.3
    t = maps.at_elevation(maps.FINE, elev, lat, lon, z, np.full(4, 10.0), maps.LAPSE_C_KM, maps.LAPSE_LIMITS)
    assert abs(t[j, i] - (10 + maps.LAPSE_C_KM)) < 0.5


def test_feels_like():
    t = np.array([20.0, 60.0, 95.0])
    f = maps.wind_chill_heat_index(t, np.array([50.0, 50.0, 50.0]), np.array([20.0, 20.0, 5.0]))
    assert abs(f[0] - 4) < 1                            # NWS chart: 20 F in a 20 mph wind feels like 4 F
    assert f[1] == 60
    assert abs(f[2] - 105) < 2                          # NWS chart: 95 F at 50% feels like 105 F


def test_feel_categories():
    f = maps.feel(np.array([-40.0, -20.0, 0.0, 30.0, 50.0, 70.0, 75.0, 85.0, 95.0, 110.0, 130.0, np.nan]),
                  np.array([0.0] * 6 + [70.0] + [70.0] * 5))
    names = [maps.CATEGORIES[int(c) - 1] for c in f[:-1]]
    assert names == ["extreme cold", "dangerous cold", "very cold", "cold", "cool", "comfortable", "muggy",
                     "hot: caution", "hot: extreme caution", "dangerous heat", "extreme heat"] and np.isnan(f[-1])


def test_build_makes_every_map():
    rng = np.random.default_rng(2)
    o = [obs(30 + rng.uniform(0, 18), -120 + rng.uniform(0, 45), rng.uniform(-5, 25), el=rng.uniform(0, 2000)) for _ in range(200)]
    out = maps.build(o, time.time(), np.zeros((maps.FINE.ny, maps.FINE.nx)))
    assert set(out) == set(maps.NAMES)
    h, v = decode(out["pressure"])
    assert h["units"] == "mb" and abs(np.nanmean(v) - 30 * maps.MB_PER_INHG) < 1
    h, v = decode(out["wind"])
    assert h["planes"] == ["u", "v"] and abs(np.nanmean(v[1]) - 10) < 0.6       # a south wind blows north
    h, v = decode(out["humidity"])
    assert h["units"] == "%" and 0 < np.nanmin(v) and np.nanmax(v) <= 100
    h, v = decode(out["feel"])
    assert len(h["categories"]) == 11 and 1 <= np.nanmin(v) and np.nanmax(v) <= 11
    h, v = decode(out["hug"])
    assert len(h["words"]) == 13 and 1 <= np.nanmin(v) and np.nanmax(v) <= 13
    h, v = decode(out["temp"])
    assert h["units"] == "F" and np.nanmin(v) >= 23 - 1 and np.nanmax(v) <= 77 + 1


def test_maps_class_publishes_and_waits_for_reports():
    class C: surface, loaded = [], time.time()
    got = {}
    class P:
        def map(self, name, gz): got[name] = gz
    m = maps.Maps(C(), publisher=P())
    assert not m.build() and not m.gz
    rng = np.random.default_rng(3)
    C.surface = [obs(30 + rng.uniform(0, 18), -120 + rng.uniform(0, 45), 10) for _ in range(80)]
    assert m.build() and set(got) >= {"temp", "pressure", "wind"} and gzip.decompress(got["temp"])[:4]


def test_surface_reads_the_sky_and_weather():
    now = time.time()
    t = csv_text([("KSTL", 38.75, -90.37, 5.0, -1.0, 270, 12, 30.01, 172)], now)
    t = t.replace("KSTL CLR,KSTL", "KSTL 261651Z 27012G28KT 2SM -RA BR FEW008 BKN015 OVC030 RMK AO2 SLP123,KSTL").replace(",10+,", ",2,")
    t = t.replace(",30.01,,,,,,,,,,,CLR,", ",30.01,,,,,,,,,,-RA BR,BKN,")
    o = clouds.surface(t, now)[0]
    assert o["sky"] == 4 and o["vis_mi"] == 2 and o["wx"] == "-RA BR"


def test_hug():
    assert maps.hug_weather({}) == 0
    assert maps.hug_weather({"wx": "TSRA", "sky": 4}) > maps.hug_weather({"wx": "-RA", "sky": 4}) > maps.hug_weather({"sky": 4}) > 0
    h = lambda f, d=40, w=5, x=0: maps.hug(np.array([float(f)]), np.array([float(d)]), np.array([float(w)]), np.array([float(x)]))[0]
    assert h(72) == 13                                  # 72 F, dry, light wind, clear: perfect
    assert h(72, x=5) < h(72) and h(72, w=30) < h(72) and h(72, d=72) < h(72)
    assert h(-25, w=25) == 1 and h(118, d=78) == 1
    assert np.isnan(maps.hug(np.array([np.nan]), np.zeros(1), np.zeros(1), np.zeros(1))[0])
