"""The point report's "category" part: every value in every unit, agreeing with the plain fields."""
import units


def test_temperature():
    assert units.temp(32) == {"F": 32, "C": 0.0, "K": 273.15, "meV": 23.54}
    assert units.temp(212)["C"] == 100.0 and units.temp(-40)["C"] == -40.0
    assert units.temp(72) == {"F": 72, "C": 22.2, "K": 295.37, "meV": 25.45}


def test_wind():
    assert units.wind({"kt": 0}) == {"kt": 0, "mph": 0.0, "kph": 0.0, "bft": 0}
    assert [units.speed(kt)["bft"] for kt in (1, 3, 4, 10, 11, 33, 34, 63, 64, 120)] == [1, 1, 2, 3, 4, 7, 8, 11, 12, 12]      # the Beaufort scale's own limits
    assert units.wind({"kt": 10, "dir": 270}) == {"dir": 270, "kt": 10, "mph": 11.5, "kph": 18.5, "bft": 3}


def test_pressure_and_distance():
    assert units.pressure(1013.25) == {"mb": 1013.25, "inHg": 29.92, "kPa": 101.33, "bar": 1.0132, "inWC": 406.8}
    assert units.distance(10) == {"mi": 10, "km": 16.09, "nmi": 8.69}


DOC = {"elev_ft": 1000, "surface": {"temp_f": 72, "dew_point_f": 60, "humidity_pct": 66, "wind": {"kt": 5, "dir": 204}, "pressure_mb": 1015.0, "visibility_mi": 10.0, "density_altitude_ft": 2100},
       "sky": {"cover_pct": 40, "ceiling_ft_agl": None, "layers": [{"cover": "SCT", "pct": 40, "base_ft_msl": 4000, "top_ft_msl": 6000, "base_ft_agl": 3000, "top_ft_agl": 5000}]},
       "radar": {"dbz": 0, "max_dbz": 0, "precip": "none", "profile": [{"ft_agl": 600, "ft_msl": 1600, "dbz": 0}]},
       "aloft": {"levels": [{"ft_msl": 4800, "ft_agl": 3800, "mb": 850, "kt": 20, "dir": 270, "temp_c": 10}]},
       "forecast": {"hours": [{"t": 1798405200, "temp_f": 66, "wind": {"kt": 9, "dir": 180}, "gust_kt": 21, "cover_pct": 100, "precip": "light rain", "precip_in": 0.05}]}}


def test_grouped_by_category_and_height():
    c = units.categories(DOC)
    assert c["temp"]["surface"]["F"] == 72 and c["temp"]["alt"] == [{"ft_msl": 4800, "ft_agl": 3800, "F": 50.0, "C": 10.0, "K": 283.15, "meV": 24.4}]
    assert c["temp"]["forecast"][0]["t"] == 1798405200 and c["temp"]["forecast"][0]["F"] == 66
    assert c["wind"]["alt"][0]["bft"] == 5 and c["wind"]["forecast"][0]["gust"]["bft"] == 5
    assert c["pressure"]["sea_level"]["mb"] == 1015.0 and c["pressure"]["alt"][0]["mb"] == 850
    assert c["visibility"]["surface"]["or_more"] is True
    assert c["cloud"]["alt"][0]["base_agl"] == {"ft": 3000, "m": 914}
    assert c["precip"]["forecast"][0] == {"t": 1798405200, "kind": "light rain", "in": 0.05, "mm": 1.3}
    assert c["height"] == {"ground_msl": {"ft": 1000, "m": 305}, "density_altitude": {"ft": 2100, "m": 640}}      # no ceiling
    assert "feels_like" not in c


def test_rainfall():
    got = {"rain_24h_in": 0.42, "radar_24h_in": 0.37, "mostly_snow": False, "from": 0, "time": 86400}
    assert units.categories({**DOC, "rainfall": got})["rainfall"] == {"surface": {"in": 0.42, "mm": 10.7, "hours": 24, "mostly_snow": False}}
    assert "rainfall" not in units.categories(DOC)


def test_nothing_known():
    assert units.categories({"elev_ft": None}) == {}
