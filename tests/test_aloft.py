import gzip, json, struct
from datetime import datetime, timezone

import numpy as np

import aloft

IDX = """1:0:d=2026122612:PRMSL:mean sea level:6 hour fcst:
2:100:d=2026122612:TMP:0.01 mb:6 hour fcst:
""" + "".join(f"{3 + k * 3}:{1000 + k * 300}:d=2026122612:TMP:{mb} mb:6 hour fcst:\n"
              f"{4 + k * 3}:{1100 + k * 300}:d=2026122612:UGRD:{mb} mb:6 hour fcst:\n"
              f"{5 + k * 3}:{1200 + k * 300}:d=2026122612:VGRD:{mb} mb:6 hour fcst:\n" for k, mb in enumerate(aloft.LEVELS_MB)) + \
      "99:9999:d=2026122612:HGT:surface:6 hour fcst:\n"


def test_runs_newest_first_at_the_nearest_hour():
    r = aloft.runs(datetime(2026, 12, 26, 16, 40, tzinfo=timezone.utc))
    assert r[0] == (datetime(2026, 12, 26, 12, tzinfo=timezone.utc), 6)
    assert r[1] == (datetime(2026, 12, 26, 6, tzinfo=timezone.utc), 12)


def test_wanted_takes_the_byte_ranges_of_our_fields():
    w = aloft.wanted(IDX)
    assert len(w) == 3 * len(aloft.LEVELS_MB)
    assert w[("TMP", 925)] == (1000, 1099) and w[("VGRD", 200)] == (1000 + 6 * 300 + 200, 9998)


def test_pressure_levels_in_feet():
    assert aloft.pressure_ft(500) == 18300 and aloft.pressure_ft(250) == 34000


def test_pack_round_trips():
    ny, nx = 105, 237
    f = {}
    for mb in aloft.LEVELS_MB:
        f[("UGRD", mb)] = np.full((ny, nx), 10.0)           # m/s
        f[("VGRD", mb)] = np.full((ny, nx), -5.0)
        f[("TMP", mb)] = np.full((ny, nx), 253.15)          # -20 C
    run = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)
    b = aloft.pack(f, run, run)
    n = struct.unpack("<I", b[:4])[0]
    h = json.loads(b[4:4 + n])
    d = np.frombuffer(b[4 + n:], np.uint8).reshape(3, h["nz"], ny, nx).astype(float)
    u, v, t = ((d[k] - h["offset"][k]) * h["scale"][k] for k in range(3))
    assert abs(u.mean() - 19.4) < 1.1 and abs(v.mean() + 9.7) < 1.1 and t.mean() == -20
    assert h["levels_ft"][3] == 18300 and h["planes"] == ["u", "v", "temp"]
