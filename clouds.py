#!/usr/bin/env python3
"""
Airport cloud reports (METARs) for SkyTag, so it can tell when an aircraft is probably hidden above the clouds.

Downloads the National Weather Service's file of every current report from aviationweather.gov every few minutes,
the way NWS asks frequent users to, and answers from memory. NWS sees one request for the whole file from this
server and never learns where anyone is.
"""
from __future__ import annotations
import csv, gzip, io, logging, math, re, threading, time, urllib.error, urllib.request
from datetime import datetime

URL = "https://aviationweather.gov/data/cache/metars.cache.csv.gz"
USER_AGENT = "arkturis-forecaster/1"
EVERY_S = 300                # the file is rebuilt every minute; stations report about once an hour, or when weather changes
RETRY_S = 60
MAX_AGE_S = 100 * 60         # an older report says little about the sky now
MAX_BYTES = 60_000_000
BOX = (23.0, 51.0, -127.5, -64.0)    # south, north, west, east: the same area as the traffic feed
MAX_RADIUS_NM = 100

_LAYER = re.compile(r"^(FEW|SCT|BKN|OVC|VV)(\d{3})(?:CB|TCU|///)?$")
_CLEAR = {"CLR", "SKC", "NCD", "NSC", "CAVOK"}
_END = {"RMK", "TEMPO", "BECMG", "NOSIG", "PROB30", "PROB40"}   # after these come remarks and forecasts, not the sky now


def sky(raw):
    """Cloud layers in a METAR as [[cover, feet above the airport], ...] ([] = clear), or None if it doesn't say."""
    layers, said = [], False
    for tok in raw.replace("=", " ").split():
        if tok in _END:
            break
        m = _LAYER.match(tok)
        if m:
            said = True
            # VV is how far up you can see into fog or snow that hides the sky: overcast, as far as anyone looking up can tell
            layers.append(["OVC" if m[1] == "VV" else m[1], int(m[2]) * 100])
        elif tok in _CLEAR:
            said = True
        elif re.match(r"^(FEW|SCT|BKN|OVC|VV)///", tok):
            return None                   # clouds of unknown height
    return layers if said else None


def visibility(v):
    """The file's visibility column in statute miles. "10+" and "6+" mean at least that, so they count as 10: no limit worth
    speaking of. None if it isn't given."""
    v = v.strip()
    if v.endswith("+"):
        return 10.0
    try:
        return min(round(float(v), 2), 10.0) if float(v) >= 0 else None
    except ValueError:
        return None


def _table(text):
    """(column index by name, rows) for a metars.cache.csv file."""
    lines = text.splitlines()
    head = next((i for i, l in enumerate(lines[:20]) if l.startswith("raw_text,")), None)
    if head is None:
        raise ValueError("no header row")
    rows = csv.reader(io.StringIO("\n".join(lines[head:])))
    col = {}
    for i, name in enumerate(next(rows)):
        col.setdefault(name.strip(), i)     # the cloud columns repeat; only the first of each name counts
    return col, rows


SKY = {"SKC": 0, "CLR": 0, "NSC": 0, "NCD": 0, "FEW": 1, "SCT": 2, "BKN": 3, "OVC": 4, "VV": 4}


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def surface(text, now=None):
    """Surface readings from a metars.cache.csv file, newest report per station, for the national maps (maps.py):
    [{"id", "t" (when it reported, seconds since 1970), "lat", "lon", "elev_m", "temp_c", "dew_c", "wind_dir", "wind_kt", "altim_inhg", "gust_kt", "vis_mi", "wx", "sky"}, ...].
    A reading the report doesn't give is None. wind_dir is None for variable wind. wx is the present-weather string
    ("-RA BR", "" for none); sky is the most cover reported, 0 clear ... 4 overcast (or the sky hidden)."""
    now = time.time() if now is None else now
    col, rows = _table(text)
    keys = ("temp_c", "dewpoint_c", "wind_dir_degrees", "wind_speed_kt", "altim_in_hg", "elevation_m", "wind_gust_kt",
            "visibility_statute_mi", "wx_string", "raw_text")
    idx = [col[k] for k in ("station_id", "observation_time", "latitude", "longitude")] + [col.get(k) for k in keys]
    out = {}
    for r in rows:
        try:
            sid, t, lat, lon = (r[i] for i in idx[:4])
            lat, lon = float(lat), float(lon)
            t = datetime.fromisoformat(t.strip().replace("Z", "+00:00")).timestamp()
        except (IndexError, ValueError):
            continue
        if not (BOX[0] <= lat <= BOX[1] and BOX[2] <= lon <= BOX[3]) or not -600 < now - t < MAX_AGE_S:
            continue
        if sid in out and out[sid][0] >= t:
            continue
        tc, dc, wd, wk, al, el, gk = (_num(r[i]) if i is not None and i < len(r) else None for i in idx[4:11])
        vis, wx, raw = (r[i] if i is not None and i < len(r) else "" for i in idx[11:])
        vis = _num(vis.strip().rstrip("+"))
        sky = max([SKY[m] for m in re.findall(r"\b(SKC|CLR|NSC|NCD|FEW|SCT|BKN|OVC|VV)\d*", raw.split(" RMK")[0])] or [None], key=lambda v: -1 if v is None else v)
        ob = {"id": sid, "t": int(t), "lat": lat, "lon": lon, "elev_m": el if el is not None and -500 < el < 5000 else None,
              "temp_c": tc if tc is not None and -60 < tc < 60 else None,
              "dew_c": dc if dc is not None and -70 < dc < 40 else None,
              "wind_dir": wd if wd is not None and 0 <= wd <= 360 else None,
              "wind_kt": wk if wk is not None and 0 <= wk < 150 else None,
              "altim_inhg": al if al is not None and 27.5 < al < 31.5 else None,
              "gust_kt": gk if gk is not None and 0 < gk < 200 else None,
              "vis_mi": vis if vis is not None and 0 <= vis <= 100 else None,
              "wx": wx.strip(), "sky": sky}
        out[sid] = (t, ob)
    return [ob for _, ob in out.values()]


def parse(text, now=None):
    """The reports in a metars.cache.csv file that say something about the sky, newest per station."""
    now = time.time() if now is None else now
    col, rows = _table(text)
    need = [col[k] for k in ("raw_text", "station_id", "observation_time", "latitude", "longitude", "elevation_m", "visibility_statute_mi")]
    out = {}
    for r in rows:
        try:
            raw, sid, t, lat, lon, elev, vis = (r[i] for i in need)
            lat, lon, elev = float(lat), float(lon), float(elev)
            t = datetime.fromisoformat(t.strip().replace("Z", "+00:00")).timestamp()
        except (IndexError, ValueError):
            continue
        if not (BOX[0] <= lat <= BOX[1] and BOX[2] <= lon <= BOX[3]) or not -500 < elev < 5000 or not -600 < now - t < MAX_AGE_S:
            continue
        layers = sky(raw)
        if layers is None or (sid in out and out[sid]["t"] >= t):
            continue
        out[sid] = {"id": sid, "lat": round(lat, 3), "lon": round(lon, 3), "elev_ft": round(elev * 3.28084), "t": int(t), "layers": layers}
        vis = visibility(vis)
        if vis is not None:
            out[sid]["vis_sm"] = vis
    return list(out.values())


class Clouds:
    def __init__(self):
        self.reports, self.loaded = [], 0.0
        self.surface = []                   # surface readings for the national maps (maps.py)
        self._tag = None

    def load(self):
        """Fetches the file if it has changed."""
        req = urllib.request.Request(URL, headers={"User-Agent": USER_AGENT})
        if self._tag:
            req.add_header("If-None-Match", self._tag)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read(MAX_BYTES)
                tag = r.headers.get("ETag")
        except urllib.error.HTTPError as e:
            if e.code == 304:
                self.loaded = time.time()
                return
            raise
        if data[:2] == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as z:
                data = z.read(MAX_BYTES)
        text = data.decode("utf-8", "replace")
        found = parse(text)
        if not found:
            raise ValueError("no usable reports")
        try:
            self.surface = surface(text)
        except (KeyError, ValueError):      # the columns changed: the clouds still work
            pass
        self.reports, self.loaded, self._tag = found, time.time(), tag

    def near(self, lat, lon, nm):
        """Current reports within nm of a point."""
        now, k, out = time.time(), math.cos(math.radians(lat)), []
        for r in self.reports:
            if now - r["t"] < MAX_AGE_S and math.hypot(r["lat"] - lat, (r["lon"] - lon) * k) * 60 <= nm:
                out.append(r)
        return out

    def run(self):
        fails = 0
        while True:
            try:
                self.load()
                if fails or not self._tag:
                    logging.info("clouds: %d airport reports", len(self.reports))
                fails = 0
            except Exception as e:
                fails += 1
                if fails in (1, 10):
                    logging.warning("clouds: %s: %s", type(e).__name__, e)
            time.sleep(EVERY_S if not fails else min(RETRY_S * fails, 1800))

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
        return self


if __name__ == "__main__":
    c = Clouds()
    c.load()
    n = sum(any(l[0] == "OVC" for l in r["layers"]) for r in c.reports)
    print(f"{len(c.reports)} airports report their sky; {n} are overcast. For example: {c.reports[0]}")
