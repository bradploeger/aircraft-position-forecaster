import gzip, io, json, struct, urllib.error
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import h5py
import numpy as np
import pytest

import aloft, area, goes, point, vapor

NOW = datetime(2026, 12, 31, 18, 40, tzinfo=timezone.utc)
G = vapor.GRID
IDX = ("1:0:d=2026123112:PRMSL:mean sea level:7 hour fcst:\n2:500:d=2026123112:PWAT:entire atmosphere (considered as a single layer):7 hour fcst:\n"
       "3:900:d=2026123112:CWAT:entire atmosphere (considered as a single layer):7 hour fcst:\n")


def tpw_file(mm, flag=None, lon0=-75.0, x_off=-0.10122, t="2026-12-31T18:31:17.4Z", signed=False):
    """A file laid out like ABI-L2-TPWC: 300 x 500 cells of 10 km, packed 16-bit numbers and an overall quality flag."""
    buf, step = io.BytesIO(), 0.00028
    scale = 100 / 65530
    with h5py.File(buf, "w") as f:
        f.attrs["time_coverage_start"] = np.bytes_(t)
        p = f.create_dataset("goes_imager_projection", data=0)
        p.attrs.update({"longitude_of_projection_origin": [lon0], "perspective_point_height": [35786023.0], "semi_major_axis": [6378137.0],
                        "semi_minor_axis": [6356752.31414], "sweep_angle_axis": np.bytes_("x")})
        for name, n, d, off in (("x", 500, step, x_off), ("y", 300, -step, 0.1281)):
            v = f.create_dataset(name, data=np.arange(n, dtype=np.int16))
            v.attrs["scale_factor"], v.attrs["add_offset"] = [d], [off]
        raw = np.where(np.isnan(mm), 65535, np.nan_to_num(mm) / scale + 0.5).astype(np.uint16)
        v = f.create_dataset("TPW", data=raw.view(np.int16) if signed else raw)
        v.attrs["scale_factor"], v.attrs["add_offset"] = [np.float32(scale)], [np.float32(0)]
        v.attrs["_FillValue"] = np.array([65535], np.uint16).view(np.int16) if signed else np.array([65535], np.uint16)
        if signed:
            v.attrs["_Unsigned"] = np.bytes_("true")
        f.create_dataset("DQF_Overall", data=np.zeros(mm.shape, np.uint8) if flag is None else flag)
    return buf.getvalue()


def cell(lat, lon, fixed):
    x, y, _ = goes.to_scan(lat, lon, fixed.proj)
    return int(round((float(y) - fixed.y0) / fixed.dy)), int(round((float(x) - fixed.x0) / fixed.dx))


@pytest.mark.parametrize("signed", [False, True])
def test_decode_keeps_only_good_retrievals(signed):
    mm, flag = np.full((300, 500), 62.5), np.zeros((300, 500), np.uint8)        # over 50: past the sign bit
    mm[0, 0], flag[0, 1], flag[0, 2], flag[0, 3] = np.nan, 4, 2, 3              # no data, cloud, and the two degraded flags
    a = vapor.decode_tpw(tpw_file(mm, flag, signed=signed)).fields["pw"]
    assert np.isnan(a[0, :4]).all() and abs(a[5, 5] - 62.5) < 0.01


def test_wet_delay_is_about_six_and_a_half_times_the_water():
    assert abs(vapor.wet_delay_m(25, 15) - 0.160) < 0.003
    assert vapor.wet_delay_m(25, -10) > vapor.wet_delay_m(25, 35)               # colder air: more delay for the same water
    assert vapor.wet_delay_m(0) == 0


def test_wanted_and_runs():
    assert vapor.wanted(IDX) == (500, 899)
    assert vapor.wanted(IDX.split("\n")[0]) is None
    assert vapor.runs(NOW)[:2] == [(datetime(2026, 12, 31, 18, tzinfo=timezone.utc), 1), (datetime(2026, 12, 31, 12, tzinfo=timezone.utc), 7)]


def test_refine_is_exact_for_a_slope():
    lat = area.NORTH - np.arange(121) * 0.25
    lon = area.WEST + np.arange(269) * 0.25
    a = lat[:, None] + lon[None, :] * 0.1
    want = G.lats()[:, None] + G.lons()[None, :] * 0.1
    assert np.abs(vapor.refine(a) - want).max() < 1e-4


class Net:
    """NOAA's servers, with one satellite scan each and one model run."""

    def __init__(self, east=None, west=None, model=20.0, out=(12,)):
        self.files = {"noaa-goes19": east, "noaa-goes18": west}
        self.model, self.out, self.asked = model, out, []

    def load(self, url):
        self.asked.append(url)
        bucket = url.split("//")[1].split(".")[0]
        if self.files[bucket] is None:
            raise OSError("down")
        if "list-type" in url:
            return b"<Key>ABI-L2-TPWC/2026/365/18/OR_ABI-L2-TPWC-M6_G19_s20263651831174_e1_c1.nc</Key>" if "/365/18/" in url else b""
        return self.files[bucket]

    def get(self, url, rng=None, timeout=60):
        self.asked.append(url)
        if self.model is None or not any(f"/{h:02d}/atmos/" in url for h in self.out):
            raise urllib.error.HTTPError(url, 404, "not yet", {}, None)
        return IDX.encode() if url.endswith(".idx") else b"field"

    def vapor(self, **kw):
        return vapor.Vapor(load=self.load, get=self.get, decode=lambda b: np.full((121, 269), self.model), **kw)


def unpack(gz):
    b = gzip.decompress(gz)
    n = struct.unpack("<I", b[:4])[0]
    return json.loads(b[4:4 + n]), np.frombuffer(b, np.uint8, offset=4 + n).reshape(2, G.ny, G.nx)


def test_satellite_where_clear_and_model_under_cloud():
    flag = np.zeros((300, 500), np.uint8)
    blank = vapor.decode_tpw(tpw_file(np.full((300, 500), 30.0)))
    j, i = cell(35.0, -90.0, blank)
    flag[j - 3:j + 4, i - 3:i + 4] = 4                                          # cloud over Memphis
    sent = []
    v = Net(east=tpw_file(np.full((300, 500), 30.0), flag)).vapor(publisher=NS(map=lambda name, gz: sent.append(name)))
    assert v.build(NOW) and sent == ["water-vapor"]
    clear, cloudy = v.at(40.0, -80.0, 59.0), v.at(35.0, -90.0)
    assert clear["source"] == "satellite" and clear["pw_mm"] == 30.0 and clear["pw_in"] == 1.18 and clear["time"] == "2026-12-31T18:31:17Z"
    assert abs(clear["zenith_wet_delay_m"] - 0.192) < 0.004
    assert cloudy["source"] == "model" and cloudy["pw_mm"] == 20.0 and cloudy["time"] == "2026-12-31T19:00:00Z"
    h, raw = unpack(v.gz)
    jj, ii = round((G.north - 40) / 0.1), round((-80 - G.west) / 0.1)
    assert abs((raw[0, jj, ii] - 1) * 0.35 - 30) < 0.2 and raw[1, jj, ii] == 2
    assert h["run"] == "2026-12-31T12Z" and h["satellite_pct"] > 50 and h["sources"] == {"1": "model", "2": "satellite"}
    _, planes = point._decoded.get("water-vapor", v.gz)                         # read like every other map
    assert abs(planes[0, 0, jj, ii] - 30) < 0.2


def test_each_source_works_alone_and_old_data_is_dropped():
    only_model = Net().vapor()
    assert only_model.build(NOW) and only_model.scan is None and only_model.at(40, -80)["source"] == "model"
    only_sat = Net(east=tpw_file(np.full((300, 500), 30.0)), model=None).vapor()
    assert only_sat.build(NOW) and only_sat.valid is None and only_sat.at(40, -80)["source"] == "satellite"
    only_sat._load = lambda url: (_ for _ in ()).throw(OSError("down"))
    assert only_sat.build(NOW + timedelta(minutes=20))                          # the scan it has is still recent
    assert not only_sat.build(NOW + timedelta(hours=2)) and only_sat.gz is None and only_sat.at(40, -80) is None


def test_nothing_is_downloaded_twice():
    net = Net(east=tpw_file(np.full((300, 500), 30.0)), west=tpw_file(np.full((300, 500), 30.0), lon0=-137.0, x_off=-0.06986))
    v = net.vapor()
    v.build(NOW)
    first = len(net.asked)
    v.build(NOW + timedelta(minutes=5))
    again = net.asked[first:]
    assert not [u for u in again if u.endswith(".nc") or (u.endswith("f007") and "t12z" in u)]


def test_in_the_point_report():
    v = Net().vapor()
    v.build(NOW)
    d = point.report(40.0, -80.0, vapor=v, now=NOW.timestamp())
    assert d["vapor"]["pw_mm"] == 20.0 and "vapor" not in d["missing"] and d["category"]["vapor"]["surface"] == {"mm": 20.0, "in": 0.79}
    d = point.report(40.0, -80.0, vapor=NS(gz=None, at=lambda *a: None), now=NOW.timestamp())
    assert "vapor" in d["missing"] and "vapor" in d["loading"]


def test_endpoint(tmp_path):
    import threading, urllib.request
    from http.server import ThreadingHTTPServer
    import feed_server

    class H(feed_server.Handler):
        feed, counter, vapor = feed_server.Feed(str(tmp_path / "feed.npz")), None, None
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/v2/maps/us/water-vapor"

    def code():
        try:
            return urllib.request.urlopen(url).status
        except urllib.error.HTTPError as e:
            return e.code
    try:
        assert code() == 503                                                    # turned off
        H.vapor = Net().vapor()
        assert code() == 503                                                    # nothing yet
        H.vapor.build(NOW)
        assert urllib.request.urlopen(url).read() == gzip.decompress(H.vapor.gz)
    finally:
        srv.shutdown()
