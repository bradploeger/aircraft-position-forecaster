import gzip, json, struct, time
from datetime import datetime, timezone

import numpy as np

import clouds, temps


def csv_text(rows, now):
    t = datetime.fromtimestamp(now - 600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    head = "raw_text,station_id,observation_time,latitude,longitude,temp_c,dewpoint_c,wind_dir_degrees,wind_speed_kt,wind_gust_kt,visibility_statute_mi,altim_in_hg,sea_level_pressure_mb,corrected,auto,auto_station,maintenance_indicator_on,no_signal,lightning_sensor_off,freezing_rain_sensor_off,present_weather_sensor_off,wx_string,sky_cover,cloud_base_ft_agl,sky_cover,cloud_base_ft_agl,flight_category,three_hr_pressure_tendency_mb,maxT_c,minT_c,maxT24hr_c,minT24hr_c,precip_in,pcp3hr_in,pcp6hr_in,pcp24hr_in,snow_in,vert_vis_ft,metar_type,elevation_m"
    lines = ["No errors", "No warnings", "1 ms", "data source=metars", f"{len(rows)} results", head]
    for sid, lat, lon, tc in rows:
        lines.append(f"{sid} 261200Z CLR,{sid},{t},{lat},{lon},{tc},,,,,10+,,,,,,,,,,,,CLR,,,,VFR,,,,,,,,,,,,METAR,100")
    return "\n".join(lines)


def test_temperatures_reads_each_station():
    now = time.time()
    got = clouds.temperatures(csv_text([("KSTL", 38.75, -90.37, 5.0), ("KMKC", 39.12, -94.59, -2.5), ("KXXX", 38.0, -91.0, "")], now), now)
    assert sorted(got) == [(38.75, -90.37, 5.0), (39.12, -94.59, -2.5)]


def test_temperatures_skip_far_away_and_old_reports():
    now = time.time()
    assert clouds.temperatures(csv_text([("EGLL", 51.47, -0.45, 8.0)], now), now) == []
    assert clouds.temperatures(csv_text([("KSTL", 38.75, -90.37, 5.0)], now), now + 3 * 3600) == []


def test_interpolate_is_near_the_airport_and_blank_far_from_any():
    g = temps.interpolate([(38.6, -91.0, 10.0)])           # 50 F at one airport
    ny, nx = temps.grid_shape()
    j, i = round((temps.NORTH - 38.6) / temps.STEP), round((-91.0 - temps.WEST) / temps.STEP)
    assert abs(g[j, i] - 50) < 0.5
    assert np.isnan(g[0, 0]) and np.isnan(g[ny - 1, nx - 1])


def test_interpolate_blends_two_airports():
    g = temps.interpolate([(38.6, -92.0, 0.0), (38.6, -90.0, 20.0)])   # 32 F and 68 F, about 175 km apart
    j, i = round((temps.NORTH - 38.6) / temps.STEP), round((-91.0 - temps.WEST) / temps.STEP)
    assert 45 < g[j, i] < 55


def test_pack_round_trips():
    g = temps.interpolate([(38.6, -91.0, 10.0)])
    b = temps.pack(g, time.time(), 1)
    n = struct.unpack("<I", b[:4])[0]
    head, cells = json.loads(b[4:4 + n]), np.frombuffer(b[4 + n:], np.uint8)
    assert head["planes"] == ["temp_f"] and cells.size == head["nx"] * head["ny"]
    j, i = round((temps.NORTH - 38.6) / temps.STEP), round((-91.0 - temps.WEST) / temps.STEP)
    assert cells[j * head["nx"] + i] - head["offset"] == 50 and cells[0] == head["no_data"]


def test_build_publishes_and_waits_for_reports():
    class C: temps, loaded = [], time.time()
    class P:
        got = None
        def temps(self, gz): P.got = gz
    t = temps.Temps(C(), publisher=P())
    assert not t.build() and t.us is None
    C.temps = [(30 + k * 0.3, -120 + k, 15.0) for k in range(60)]
    assert t.build() and P.got == t.us and gzip.decompress(t.us)[:4]
