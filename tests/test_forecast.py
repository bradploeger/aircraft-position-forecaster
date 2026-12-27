import io, urllib.error
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import numpy as np

import forecast, point

RUN = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
SHAPE = (105, 237)


def idx(fh):
    since = (fh - 1) // 6 * 6
    rows = [("HGT", "surface", f"{fh} hour fcst"), ("TMP", "2 m above ground", f"{fh} hour fcst"), ("TMP", "850 mb", f"{fh} hour fcst"),
            ("UGRD", "10 m above ground", f"{fh} hour fcst"), ("VGRD", "10 m above ground", f"{fh} hour fcst"), ("GUST", "surface", f"{fh} hour fcst"),
            ("PRATE", "surface", f"{fh} hour fcst"), ("PRATE", "surface", f"{since}-{fh} hour ave fcst"),
            ("TCDC", "entire atmosphere", f"{fh} hour fcst"), ("TCDC", "entire atmosphere", f"{since}-{fh} hour ave fcst")]
    return "\n".join(f"{i + 1}:{i * 100}:d=2026122712:{v}:{l}:{w}:" for i, (v, l, w) in enumerate(rows))


def fake(out_to=999, runs_out=(RUN,), rate=lambda fh: 0.0):
    """(get, decode, what was asked for): a GFS whose fields are the same everywhere."""
    asked = []

    def get(u, rng=None, timeout=60):
        fh = int(u.split(".f")[1][:3])
        if fh > out_to or not any(f"gfs.{r:%Y%m%d}/{r:%H}/" in u for r in runs_out):
            raise urllib.error.HTTPError(u, 404, "", {}, io.BytesIO())
        if rng is None:
            return idx(fh).encode()
        asked.append((fh, rng[0] // 100))
        return fh, rng[0] // 100

    def decode(msg):
        fh, k = msg
        return np.full(SHAPE, {0: 1000.0, 1: 273.15 + fh, 3: 0.0, 4: -5.0, 5: 10.0, 7: rate(fh), 8: 40.0}[k])
    return get, decode, asked


def test_reads_the_run_and_answers_for_a_point():
    get, decode, asked = fake()
    f = forecast.Forecast(get, decode)
    now = RUN + timedelta(hours=7, minutes=30)
    assert f.build(now) and f.run_time == RUN
    d = f.at(39.0, -105.0, 1000 * 3.28084, now.timestamp())
    assert d["run"] == "2026-12-27T12Z" and len(d["hours"]) == 17
    h = d["hours"][0]
    assert h["t"] == (RUN + timedelta(hours=9)).timestamp() and h["temp_f"] == 48 and h["cover_pct"] == 40       # 9 C
    assert h["wind"] == {"kt": 10, "dir": 360} and h["gust_kt"] == 19 and h["precip"] == "none"
    n = len(asked)
    assert f.build(now) and len(asked) == n                                    # the same run isn't read twice
    assert f.at(39.0, -105.0, None, (RUN + timedelta(hours=10)).timestamp())["hours"][0]["temp_f"] == 54          # past steps drop out
    assert f.at(60.0, -105.0, None, now.timestamp()) is None


def test_temperature_is_moved_to_the_points_height():
    get, decode, _ = fake()
    f = forecast.Forecast(get, decode)
    f.build(RUN + timedelta(hours=7))
    high = f.at(39.0, -105.0, 2000 * 3.28084, RUN.timestamp())["hours"][0]["temp_f"]
    assert high == round((9 - 6.5) * 9 / 5 + 32)


def test_rain_over_the_last_three_hours():
    # 2 mm/h from 6 to 9, then 6 mm/h from 9 to 12: the average since 6 is 2 at 9 and 4 at 12
    get, decode, _ = fake(rate=lambda fh: {9: 2, 12: 4}.get(fh, 0) / 3600)
    f = forecast.Forecast(get, decode)
    f.build(RUN + timedelta(hours=10))                                         # starts at 12, so 9 is read just for this
    h = f.at(39.0, -105.0, None, (RUN + timedelta(hours=10)).timestamp())["hours"]
    assert h[0]["precip"] == "moderate rain" and h[0]["precip_in"] == 0.71 and h[1]["precip"] == "none"


def test_uses_the_run_before_until_the_newest_is_all_out():
    old = RUN - timedelta(hours=6)
    get, decode, _ = fake(runs_out=(old,))
    f = forecast.Forecast(get, decode)
    assert f.build(RUN + timedelta(hours=4)) and f.run_time == old
    get, decode, _ = fake(out_to=20)
    assert not forecast.Forecast(get, decode).build(RUN + timedelta(hours=4))


def test_in_the_report():
    get, decode, _ = fake()
    f = forecast.Forecast(get, decode)
    assert point.report(39.0, -105.0, forecast=f, now=RUN.timestamp())["loading"] == ["forecast"]
    f.build(RUN)
    d = point.report(39.0, -105.0, forecast=f, now=RUN.timestamp())
    assert "forecast" not in d["missing"] and d["forecast"]["every_h"] == 3 and d["summary"] == ""     # the summary is about now


def test_first_hours_lean_on_the_clouds_there_now():
    get, decode, _ = fake()                                                    # the model says 40% everywhere
    f = forecast.Forecast(get, decode)
    f.build(RUN + timedelta(hours=7))
    cover = lambda hour, ahead: f.at(39.0, -105.0, None, (RUN + timedelta(hours=hour)).timestamp(), ahead)["hours"][0]["cover_pct"]
    assert cover(8, lambda h: 100.0) == 100                                    # an hour ahead: the clouds alone
    assert cover(7, lambda h: 100.0) == 85 and cover(6, lambda h: 100.0) == 70  # 2 and 3 hours: 25% and 50% model
    assert cover(8, lambda h: float("nan")) == 40
    later = f.at(39.0, -105.0, None, (RUN + timedelta(hours=8)).timestamp(), lambda h: 100.0)["hours"][1]
    assert later["cover_pct"] == 40
