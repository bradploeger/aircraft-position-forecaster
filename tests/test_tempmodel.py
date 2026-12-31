import io, json, urllib.error
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

import aloft, maps, tempmodel

NOW = datetime(2026, 12, 27, 16, 30, tzinfo=timezone.utc)
SHAPE = (105, 237)


def model(tmp_path, weights=None, elev=None, runs_out=None, t2=280.0):
    """A Model with only the named columns weighted, on a GFS that is the same everywhere: 6.5 C/km, ground at 0 m."""
    p = tmp_path / "w.json"
    p.write_text(json.dumps({"columns": tempmodel.COLUMNS, "weights": [(weights or {}).get(c, 0.0) for c in tempmodel.COLUMNS]}))
    asked = []

    def get(u, rng=None, timeout=60):
        if runs_out and not any(f"gfs.{r:%Y%m%d}/{r:%H}/" in u for r in runs_out):
            raise urllib.error.HTTPError(u, 404, "", {}, io.BytesIO())
        fh = int(u.split(".f")[1][:3])
        if rng is None:
            names = [("TMP", "2 m above ground"), ("HGT", "surface"), ("TMP", "500 mb")] + [(v, f"{mb} mb") for mb in tempmodel.LEVELS_MB for v in ("HGT", "TMP")]
            return "\n".join(f"{i + 1}:{i * 100}:d=x:{v}:{l}:{f'{fh} hour fcst' if fh else 'anl'}:" for i, (v, l) in enumerate(names)).encode()
        asked.append((u[-4:], rng[0] // 100))
        return rng[0] // 100

    def decode(k):
        km = {1000: 0.1, 925: 0.8, 850: 1.5, 700: 3.0}
        v = [t2, 0.0, None] + [x for mb in tempmodel.LEVELS_MB for x in (km[mb] * 1000, 280 - 6.5 * km[mb])]
        return np.full(SHAPE, v[k])
    elev = np.zeros((maps.FINE.ny, maps.FINE.nx)) if elev is None else elev
    return tempmodel.Model(elev, maps.FINE, str(p), get, decode), asked


def airports(z_m=0.0, temp=10.0, **more):
    return [{"lat": lat, "lon": lon, "temp_c": temp, "elev_m": z_m, "dew_c": 0.0, "wind_kt": 5.0, "sky": 0, **more}
            for lat in np.arange(25, 50, 1.0) for lon in np.arange(-124, -66, 2.0)]


def test_the_shipped_weights_fit_the_columns():
    m = tempmodel.Model(maps.load_elevation(), maps.FINE)
    assert len(m.weights) == len(tempmodel.COLUMNS) and np.isfinite(m.weights).all()


def test_weights_for_other_columns_are_refused(tmp_path):
    p = tmp_path / "w.json"
    p.write_text(json.dumps({"columns": ["up"], "weights": [1]}))
    with pytest.raises(ValueError):
        tempmodel.Model(np.zeros((maps.FINE.ny, maps.FINE.nx)), maps.FINE, str(p))


def test_reads_two_steps_once_and_falls_back_to_an_older_run(tmp_path):
    m, asked = model(tmp_path, runs_out=[datetime(2026, 12, 27, 6, tzinfo=timezone.utc)])       # the 12Z run isn't out
    assert m.load(NOW) and m.run_time.hour == 6 and sorted(t.hour for t in m.steps) == [15, 18]
    assert len(asked) == 20 and {a for a, _ in asked} == {"f009", "f012"}
    assert m.load(NOW) and len(asked) == 20
    assert m.load(NOW + timedelta(hours=2)) and len(asked) == 30                                # only the new step
    m, _ = model(tmp_path, runs_out=[datetime(2020, 1, 1, tzinfo=timezone.utc)])
    assert not m.load(NOW) and m.map(airports(), NOW.timestamp()) is None


def test_no_answer_from_an_old_run_or_another_time(tmp_path):
    m, _ = model(tmp_path)
    assert m.gfs(NOW.timestamp()) is None
    m.load(NOW)
    assert m.gfs(NOW.timestamp())["t2"].dtype == np.float32
    assert m.gfs((NOW + timedelta(hours=5)).timestamp()) is None


def test_flat_ground_reads_what_the_airports_do(tmp_path):
    m = tempmodel.Model(np.zeros((maps.FINE.ny, maps.FINE.nx)), maps.FINE)          # the real weights
    fake, _ = model(tmp_path)
    fake.load(NOW)
    m.steps, m.run_time = fake.steps, fake.run_time
    t = m.map(airports(), NOW.timestamp())
    assert t.shape == (maps.FINE.ny, maps.FINE.nx) and np.nanmax(np.abs(t - 10)) < 0.05


def test_higher_ground_uses_the_weights(tmp_path):
    elev = np.zeros((maps.FINE.ny, maps.FINE.nx))
    elev[:, 300:] = 1.0
    m, _ = model(tmp_path, {"up": -4.0}, elev)
    m.load(NOW)
    t = m.map(airports(), NOW.timestamp())
    assert abs(t[100, 100] - 10) < 0.01 and abs(t[100, 400] - 6) < 0.01
    m, _ = model(tmp_path, {"gfs air": 1.0}, elev)
    m.load(NOW)
    assert abs(m.map(airports(), NOW.timestamp())[100, 400] - 3.5) < 0.01           # the model's 6.5 C/km


def test_missing_readings_are_filled_in(tmp_path):
    m = tempmodel.Model(maps.load_elevation(), maps.FINE)
    fake, _ = model(tmp_path)
    fake.load(NOW)
    m.steps, m.run_time = fake.steps, fake.run_time
    t = m.map(airports(dew_c=None, wind_kt=None, sky=None), NOW.timestamp())
    g = maps.FINE
    lower_48 = np.s_[round((g.north - 50) / g.step):round((g.north - 24) / g.step), round((-125 - g.west) / g.step):round((-66 - g.west) / g.step)]
    assert np.isfinite(t[lower_48]).mean() > 0.9


def test_sun():
    high, late = tempmodel.sun(np.array([40.0]), np.array([-105.0]), datetime(2026, 6, 21, 19, tzinfo=timezone.utc).timestamp())
    assert high[0] > 0.95 and abs(late[0]) < 0.01                                   # noon, sun time, in June
    assert tempmodel.sun(np.array([40.0]), np.array([-105.0]), datetime(2026, 12, 21, 7, tzinfo=timezone.utc).timestamp())[0][0] < -0.9


def test_maps_use_it_when_they_can(tmp_path):
    elev = np.zeros((maps.FINE.ny, maps.FINE.nx))
    elev[:, 300:] = 1.0
    m, _ = model(tmp_path, {"up": -4.0}, elev)
    from test_maps import decode
    obs = airports(wind_dir=180.0, altim_inhg=30.0, vis_mi=10.0, wx="")
    read = lambda: decode(maps.build(obs, NOW.timestamp(), elev, m)["temp-elevation"])[1][0, 100, 400]
    assert read() == 38                                                             # no GFS yet: 6.5 C/km, 3.5 C
    m.load(NOW)
    assert read() == 43                                                             # 6 C
