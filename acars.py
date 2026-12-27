"""Routes that aircraft send over ACARS and VDL2, from adsb.lol's aircraft data links.

An FPN message is the route in the flight computer: departure, arrival, fixes and airways, and often the departure and arrival
procedures and the landing runway. parse_fpn() turns one into the same kind of route string as SWIM's, for swim_ingest.expand_route.

So far only tools/replay_history.py uses this, on the daily archive. Live messages: wss://api.adsb.lol/1/aircraft-data-links, with an
adsb.lol API key; its frames are the same JSON as the archive's lines.
"""
from __future__ import annotations
import re

SECTION = re.compile(r":(DA|AA|CR|R|D|F|A|AP|CA|DT|AL):")
COORDS = re.compile(r",([NS])(\d\d)(\d{3})([EW])(\d{3})(\d{3})")           # N38513W078123 = 38 51.3 N, 78 12.3 W


def _strings(o):
    if isinstance(o, str):
        yield o
    elif isinstance(o, (dict, list)):
        for v in (o.values() if isinstance(o, dict) else o):
            yield from _strings(v)


def _find(o, key):
    if isinstance(o, dict):
        if isinstance(o.get(key), str):
            return o[key]
        o = list(o.values())
    return next((r for r in (_find(v, key) for v in o) if r), None) if isinstance(o, list) else None


def read_message(j):
    """(time, ICAO address or None, registration without punctuation, text) of a message with a route in it, or None."""
    text = next((s for s in _strings(j) if "FPN" in s and ":F:" in s), None)
    if text is None:
        return None
    text = re.sub(r"[\r\n]", "", text[text.index("FPN"):])
    if "vdl2" in j:
        v = j["vdl2"]
        ends = [v["avlc"].get(k) or {} for k in ("src", "dst")]
        hx = next((e["addr"].lower() for e in ends if e.get("type") == "Aircraft"), None)
        return float(v["t"]["sec"]), hx, re.sub(r"[^A-Z0-9]", "", (_find(v, "reg") or "").upper()), text
    return float(j["timestamp"]), None, re.sub(r"[^A-Z0-9]", "", (j.get("tail") or "").upper()), text


def parse_fpn(text):
    """{"dep", "arr", "route", "runway" (landing, or None), "points": {fix: (lat, lon)}}, or None if there's no route in it."""
    text = re.sub(r"[0-9A-F]{4}$", "", re.sub(r"[\r\n]", "", text))        # the checksum
    text = re.sub(r"/(FN|SN)[A-Z0-9]+", "", text)
    parts = SECTION.split(text)
    parts = list(zip(parts[1::2], parts[2::2]))
    get = dict(reversed(parts))
    if len(get.get("DA", "")) < 4 or len(get.get("AA", "")) < 4:
        return None
    leg, sid, star = [], "", ""
    for k, v in parts:
        if k == "A":                               # what follows is the arrival and approach, given by the procedure
            star = re.sub(r"\(.*", "", v)
            break
        if k in ("AA", "CR") and ".." in v:
            leg.append(v.split("..", 1)[1])
        elif k == "F":
            leg.append(v)
        elif k == "D":
            sid = re.sub(r"\(.*", "", v) + "."
    route = "..".join(leg)
    points = {}
    for m in re.finditer(r"([A-Z0-9]{2,6})" + COORDS.pattern, route):
        n, y, ym, e, x, xm = m.groups()[1:]
        points[m[1]] = ((int(y) + int(ym) / 600) * (1 if n == "N" else -1), (int(x) + int(xm) / 600) * (1 if e == "E" else -1))
    route = COORDS.sub("", route)
    if sid:                                        # REBLL5.OTTTO, then a route that starts at OTTTO again
        fix = sid.strip(".").partition(".")[2]
        route = sid + (route[len(fix):].lstrip(".") if fix and re.match(fix + r"(\.|$)", route) else route)
    if star:                                       # FROGZ5.DOWRY here is DOWRY.FROGZ5 in a filed route
        name, _, fix = star.partition(".")
        route += ".." + (fix + "." if fix else "") + name
    if not route.strip("."):
        return None
    runway = re.search(r"\((\d\d[LRC]?)O?\)", "".join(v for k, v in parts if k in ("AA", "CR", "A")))
    return {"dep": get["DA"][:4], "arr": get["AA"][:4], "route": route, "runway": runway[1] if runway else None, "points": points}
