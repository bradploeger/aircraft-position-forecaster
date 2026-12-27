# MSCLO API

Live aircraft over the lower 48 states, with forecasts up to 30 minutes ahead for flights on an FAA flight plan, plus airport cloud
reports. It's free, and there is no key, no account and no tracking.

**Base URL:** `https://msclo.arkturis.com`

The older address, `https://ads-b.arkturis.com`, gives the same answers but is being retired: please switch.

```bash
curl --compressed "https://msclo.arkturis.com/v2/point/40.7/-73.9/25"
```

> **Not for navigation.** Positions can be late, wrong or missing, and forecasts are estimates. Don't use this for flying, separating
> aircraft, or anything where a mistake could hurt someone.

**Contents:** [Quick start](#quick-start) · [How it works](#how-it-works) · [Endpoints](#endpoints) · [Parameters](#parameters) ·
[Aircraft fields](#aircraft-fields) · [Forecast paths](#forecast-paths) · [MSCLO Traffic](#msclo-traffic) · [Cloud reports](#cloud-reports) · [3D weather radar](#3d-weather-radar) ·
[3D clouds](#3d-clouds) · [Errors](#errors) ·
[Limits and good manners](#limits-and-good-manners) · [Privacy](#privacy) · [Data terms](#data-terms) · [Run your own](#run-your-own)

There is also a machine-readable description, [openapi.yaml](openapi.yaml), for generating clients.

## Quick start

Answers use the same JSON shape as the adsb.lol and ADSBExchange v2 APIs, so many existing clients work by changing the base URL.

**Python** (no packages needed)

```python
import gzip, json, urllib.request

req = urllib.request.Request("https://msclo.arkturis.com/v2/point/40.7/-73.9/25",
                             headers={"User-Agent": "my-project/1.0", "Accept-Encoding": "gzip"})
with urllib.request.urlopen(req, timeout=10) as r:
    body = r.read()
    if r.headers.get("Content-Encoding") == "gzip":
        body = gzip.decompress(body)
for a in json.loads(body)["ac"]:
    print(a.get("flight", "?"), a.get("t", ""), a["alt_baro"], a["dst"], "nm away")
```

**JavaScript** (works from any web page: CORS is open)

```js
const r = await fetch("https://msclo.arkturis.com/v2/point/40.7/-73.9/25?path=1");
if (!r.ok) throw new Error(`HTTP ${r.status}`);
const { ac } = await r.json();
const flights = ac.filter(a => a.type === "forecast");
```

## How it works

The forecaster combines ADS-B positions from [adsb.lol](https://adsb.lol) with FAA flight plans, routes and radar positions. It writes a
new set of forecasts every 5 seconds, and each answer is worked out for the moment you ask. There are two kinds of aircraft:

| `type` | What the position is |
|---|---|
| `forecast` | An aircraft with an FAA route. Its position is moved along that route to now (or to `lead` seconds from now). |
| `observed` | Any other aircraft. Its position is the last one actually reported, and `seen_pos` says how old it is. It is never guessed forward. It is listed until the report is `observed_max_s` old (in each answer): 105% of the current time between the forecaster's adsb.lol queries, so it stays listed until the next query refreshes it (2 minutes when the forecaster isn't polling the whole country). |

**Coverage depends on demand.** adsb.lol allows a limited number of queries a day, so the forecaster only asks while someone has requested
traffic in the last 15 minutes. Every traffic request counts, yours included. Each query normally covers the whole lower 48; if it falls back to
smaller areas, those people are asking about come first.

## Endpoints

All are `GET` and return JSON. A trailing slash is allowed.

| Path | Returns |
|---|---|
| `/v2/point/{lat}/{lon}/{nm}` | Aircraft within `nm` nautical miles (up to 250) of a point, nearest first |
| `/v2/lat/{lat}/lon/{lon}/dist/{nm}` | The same, in adsb.lol's longer form |
| `/v2/box/{south}/{north}/{west}/{east}` | Aircraft inside a box |
| `/v2/all` | Every aircraft in the feed |
| `/v2/hex/{hex}` | Aircraft by ICAO 24-bit address. Several: `/v2/hex/a1b2c3,a4d5e6` |
| `/v2/callsign/{callsign}` | By callsign, such as `DAL1482` |
| `/v2/reg/{registration}` | By registration, such as `N301DN` |
| `/v2/traffic/{lat}/{lon}/{nm}`, `/v2/traffic/all` | Fixes, speeds and routes, for working out positions yourself. See [MSCLO Traffic](#msclo-traffic) |
| `/v2/traffic/routes/{id},{id}` | Those routes (up to 500) |
| `/v2/clouds/{lat}/{lon}/{nm}` | Airport cloud reports within `nm` (up to 100) of a point. See [Cloud reports](#cloud-reports) |
| `/v2/storms/{lat}/{lon}/{nm}` | 3D weather radar around a point. See [3D weather radar](#3d-weather-radar) |
| `/v2/storms/us` | The same for the whole lower 48, in coarser cells |
| `/v2/weather/{lat}/{lon}` | The weather at a point, read off every product here: surface, clouds, radar at each height and winds aloft. See [Weather at a point](#weather-at-a-point) |
| `/v2/maps/us/{name}` | National surface maps from airport reports, every 30 minutes: `temp`, `temp-elevation` (temperature at the ground's real elevation, from the airports, NOAA's GFS model and [our own temperature model](../README.md#temperature-at-elevation)), `feels-like`, `dew-point`, `humidity` (%), `feel` (categories listed in the header), `hug` (the weather overall, 1 to 13, 13 perfect; words in the header), `pressure` (mb), `wind` (east and north components, kt), `visibility` (miles, 10 meaning 10 or more: the nearest station's newest report), and `winds-aloft` (wind and temperature at seven levels from 2,500 to 38,600 ft, from the GFS model every 6 hours; per-plane `offset` and `scale`, see `aloft.py`). Binary: one byte per cell per plane, value = (byte − `offset`) × `scale`, 0 for no data. The surface maps are extrapolated from airports and may be incorrect; show their `notice`. See `maps.py` |
| `/v2/maps/us/rain-24h`, `/v2/maps/us/rain-24h-radar` | The last 24 hours of rain and melted snow, in inches of water, every hour: radar corrected with gauges, and radar alone. 0.05 degree cells, about an hour and a half behind. The same binary format, except that a byte's value is `values[byte]` in the header (fine steps for light rain, big ones for heavy), not `offset` and `scale`. `from` and `time` are the start and end, `stations` the gauges used. Estimated, and may be incorrect, most of all in snow and in the western mountains; show the `notice`. See `rainfall.py` |
| `/v2/clouds/us` | 3D clouds, rain and snow for the whole lower 48. See [3D clouds](#3d-clouds) |
| `/v2/clouds/3d/{lat}/{lon}/{nm}` | The same around a point |
| `/v2/clouds/us/frames` | The last eight hours of national cloud pictures, and how the weather is moving. See [The loop](#the-loop) |
| `/v2/clouds/us/at/{id}` | One of those pictures |
| `/health` | Whether the feed is fresh, how many aircraft it holds, and how many requests of each type the server answered in the last 24 hours |
| `/v2/status` | The server's own status as JSON: aircraft counts over 24 hours, adsb.lol queries, ADSBItalia requests when it's in use, the error model, and the state of each MSCLO product, and requests per type per hour. `/status` shows it as a page |

- Latitude and longitude are decimal degrees; west and south are negative. Write them as plain numbers (`40.7`, not `4.07e1`).
- **Locations are rounded to 0.1°** for [privacy](#privacy), and the radius is widened by 4.5 nm so nothing near you is missed. You can get
  aircraft slightly outside the radius you asked for. Boxes are rounded outward.
- The hex, callsign and registration lookups take up to 100 values separated by commas, in upper or lower case. Any that aren't in the feed are simply left out.

## Parameters

| Parameter | Default | Meaning |
|---|---|---|
| `path=1` | off | Adds each forecast aircraft's [path](#forecast-paths) for up to the next 30 minutes |
| `lead=SECONDS` | `0` | Moves `forecast` aircraft this far into the future, 0 to 900. `observed` aircraft stay where they were last seen |

Both work on every aircraft endpoint. They do nothing on `/v2/clouds`, `/v2/storms`, `/v2/weather` and `/health`.

## Aircraft fields

This made-up example shows both kinds (`/v2/point/40.7/-73.9/40`):

```json
{
  "ac": [
    {
      "id": "a1b2c3-N301DN-A321", "hex": "a1b2c3", "type": "forecast", "flight": "DAL1482", "r": "N301DN", "t": "A321", "desc": "AIRBUS A-321",
      "ownOp": "Delta Air Lines", "squawk": "2214", "category": "A3",
      "lat": 40.75976, "lon": -73.95051, "alt_baro": 9005, "dep": "KLGA", "arr": "KATL",
      "gs": 402.5, "track": 241.3, "baro_rate": 1250, "seen_pos": 4.5, "seen": 4.5,
      "forecast": { "sigma_nm": 0.1, "phase": "terminal", "route": true, "lead_s": 0.0 },
      "dst": 4.26, "dir": 327.4
    },
    {
      "id": "a4d5e6-N172SP-C172", "hex": "a4d5e6", "type": "observed", "flight": "N172SP", "r": "N172SP", "t": "C172", "desc": "CESSNA 172 Skyhawk",
      "squawk": "1200", "category": "A1", "lat": 40.8123, "lon": -73.7011, "alt_baro": 2400,
      "gs": 98.0, "track": 15.0, "baro_rate": 0, "seen_pos": 11.3, "seen": 11.3, "dst": 11.28, "dir": 53.2
    }
  ],
  "msg": "No error", "now": 1798035230907, "total": 2, "ctime": 1798035230907, "ptime": 2, "feed_age_s": 0.3, "observed_max_s": 91.4,
  "attribution": "Contains data from adsb.lol (ODbL). ..."
}
```

**A field is left out when its value isn't known**, so check before you use one. Only `id`, `type`, `lat`, `lon`, `alt_baro`, `seen` and
`seen_pos` are always there.

| Field | Meaning |
|---|---|
| `id` | Identifier to tell aircraft apart: ICAO address, registration and type, such as `a1b2c3-N301DN-A321`, with `?` for what isn't known. Without an address it starts with `~` and the callsign. It stays the same while the aircraft is tracked |
| `hex` | ICAO 24-bit address, lower case. Missing when an aircraft is known only from FAA data, or when the FAA lists it under another aircraft's address |
| `type` | `forecast` or `observed` ([above](#how-it-works)) |
| `flight` | Callsign |
| `r`, `t`, `desc` | Registration, ICAO type code, and type in words |
| `ownOp` | Owner or operator |
| `category` | ADS-B emitter category, such as `A3` |
| `squawk`, `emergency` | Transponder code and emergency state, as reported |
| `flags` | Any of `military`, `interesting` and `pia` (a privacy address, not the aircraft's permanent one) |
| `lat`, `lon` | Position in degrees |
| `alt_baro` | Altitude in feet, or the string `"ground"` |
| `gs`, `track`, `baro_rate` | Ground speed (knots), track (degrees true) and vertical speed (feet per minute), from the last report |
| `dep`, `arr` | Departure and arrival airports as filed with the FAA, such as `KLGA`, `LGA` or `1N7` |
| `seen_pos`, `seen` | Seconds between the last real report and the position shown. Both are the same here |
| `forecast.sigma_nm` | Expected error of the position, in nautical miles |
| `forecast.phase` | `ground`, `terminal`, `route`, `turning`, `climb_desc` or `cruise` |
| `forecast.route` | `true`: it's following an FAA route |
| `forecast.lead_s` | The `lead` you asked for |
| `forecast.arrive_s` | With `path=1`: seconds until it should have landed, if known |
| `dst`, `dir` | Distance (nm) and bearing (degrees true) from the **rounded** point. Point searches only. For exact figures, work them out from your own position |

Around the list:

| Field | Meaning |
|---|---|
| `total` | Number of aircraft in `ac` |
| `now`, `ctime` | When the answer was made, in milliseconds since 1970 (UTC) |
| `ptime` | Milliseconds it took |
| `feed_age_s` | Age of the forecasts behind it. Normally under 10 |
| `observed_max_s` | How old an `observed` aircraft's report can be and still be listed: 105% of the current time between the forecaster's adsb.lol queries (120 when it isn't polling the whole country) |
| `stale` | `true` when they're over a minute old. Otherwise left out |
| `attribution` | Credit to pass on. See [Data terms](#data-terms) |

## Forecast paths

With `path=1`, each `forecast` aircraft gets a list of points along its route:

```json
"path": [[29.7, 40.733, -74.007, 9600, 0.22], [59.7, 40.706, -74.064, 10200, 0.34], [119.7, 40.652, -74.178, 11400, 0.58]]
```

Each point is `[seconds from now, latitude, longitude, altitude in feet, expected error in nm]`. Points start 30 seconds apart and spread out to
5 minutes apart, and the list ends early if the flight should land first. To move an aircraft smoothly, start at its `lat`/`lon` at time 0 and draw straight lines
between points; then you only need to ask again every 10 seconds or so.

## MSCLO Traffic

`/v2/traffic` doesn't say where aircraft are. It says how to work out where they are, at any moment: the last real fix, the speed, and the
route ahead. Your device does the arithmetic, so motion is smooth at any frame rate and turns happen where the route turns. Ask again every
15 seconds or so for newer fixes. It has its own format, not adsb.lol's.

[`clients/msclo-traffic.js`](../clients/msclo-traffic.js) does all of this, with no dependencies:

```js
import { Traffic } from "./msclo-traffic.js";
const traffic = new Traffic();
const load = async () => traffic.load(await (await fetch("https://msclo.arkturis.com/v2/traffic/40.7/-73.9/40")).json());
await load(); setInterval(load, 15000);
const draw = () => { for (const a of traffic.at(Date.now() / 1000)) plot(a.lat, a.lon, a.alt, a.track, a.kind); requestAnimationFrame(draw); };
draw();
```

For another language, port that file and check it against [`tests/traffic_vectors.json`](../tests/traffic_vectors.json), which has worked answers.

The FAA's records and ADS-B's are separate lists, and `links` says which belong together:

```json
{
  "generated": 1798035230.9, "max_age_s": 900, "line_max_s": 91.4,
  "sigma_step_s": 30, "sigma": {"route": [0.2, 0.26]}, "radar_age_s": {"route": 15},
  "faa": [{"flight": "DAL1482", "t": "A321", "dep": "KLGA", "arr": "KATL", "phase": "route",
           "fix": [1798035221.0, 40.71, -74.05, 21000, 402, 241, 0, 1200, 35000, 0], "route": "1f0c3b7a99d2", "next": 3, "end": 1798041000.5}],
  "adsb": [{"id": "a1b2c3-N301DN-A321", "hex": "a1b2c3", "flight": "DAL1482", "r": "N301DN", "t": "A321", "phase": "climb_desc",
            "fix": [1798035226.4, 40.70502, -74.0644, 21100, 402.5, 241.3, 0.1, 1250, 35000, 0]}],
  "links": {"a1b2c3": {"flight": "DAL1482", "on": true, "route": "1f0c3b7a99d2", "next": 3, "end": 1798041000.5, "dep": "KLGA", "arr": "KATL", "phase": "route", "sel": 35000}},
  "routes": {"1f0c3b7a99d2": [[40.7772, -73.8726], [40.6, -74.2]]},
  "attribution": {"adsb": "Contains data from adsb.lol (ODbL)", "faa": "Derived from FAA SWIM data. Not for navigation."}
}
```

- `fix`: time (seconds since 1970), latitude, longitude, altitude (ft), ground speed (kt), track (degrees), acceleration (kt/s), vertical
  rate (ft/min), altitude it will level off at (or `null`), and 1 if it's on the ground.
- `route` and `next`: the way ahead is a great circle from the fix to point `next` (counting from 0) of the route, then on to each point after.
- `end`: when it should have landed. Drop it 2 minutes later. `land`: `[lat, lon, elevation]` of the touchdown when it's lined up with a
  runway: move it straight from the fix to there, arriving at `end`.
- `links`: keyed by `hex`. `on` true means it's confirmed on that flight's route; false means it's a match that isn't confirmed, or it's
  off the route just now. Either way it's one aircraft, so don't draw the flight as well.
- **No route, or `on` false:** move it in a straight line along its track at its ground speed.
- **Two fixes for one aircraft:** use the fresher, counting a radar fix as `radar_age_s` seconds older for its phase.
- **How long to show a fix:** `max_age_s` on a route, `line_max_s` in a straight line.
- `sigma`: expected error (nm) by phase, one value per `sigma_step_s` of the fix's age.

**Distance along a route** `h` seconds after the fix, in nm, with ground speed `v` and acceleration `a`:
`(v·h + 60·a·(h − 60·(1 − e^(−h/60)))) / 3600`.

**Settling onto the route.** An aircraft is seldom pointed exactly at the next fix, and it doesn't swing round to it at once. So to the position
on the route, add the difference between its own track and the course to the route's first point at least 1 nm ahead: north
`(cos track − cos course)·s` and east `(sin track − sin course)·s`, where `s = v·h·e^(−(h/300)²)/3600` nm. It starts out the way it was
really going and is on the route within about ten minutes. Without this, positions in the first few minutes are worse than a straight line.

**Routes never change.** A new route gets a new id, so keep the ones you have. With `?routes=0` the answer leaves them out, and you fetch only
the ones you don't have from `/v2/traffic/routes/`.

**What's in an area:** anything that can have reached it since its last fix or can in the next 2 minutes, so expect aircraft outside your circle
and drop them after working out where they are.

**Clocks:** positions depend on your clock, and 5 seconds is 0.6 nm for an airliner. To check it, compare it with the answer's `Date` header plus
`Age`, if there is one.

## Cloud reports

`/v2/clouds/{lat}/{lon}/{nm}` returns what airports in and near the lower 48 last reported about the sky and visibility, from the National Weather
Service. It works even when the traffic feed is down.

```json
{
  "stations": [
    { "id": "KJFK", "lat": 40.639, "lon": -73.764, "elev_ft": 10, "t": 1798033860,
      "layers": [["FEW", 4100], ["BKN", 7500], ["BKN", 18000]], "vis_sm": 10.0 }
  ],
  "now": 1798035230, "attribution": "NOAA/NWS Aviation Weather Center"
}
```

| Field | Meaning |
|---|---|
| `id`, `lat`, `lon` | Airport or weather station |
| `elev_ft` | Its height above sea level, in feet |
| `t` | When it reported, in **seconds** since 1970 (UTC). Reports older than 100 minutes are left out |
| `layers` | `[cover, feet above the airport]` for each layer. Add `elev_ft` for the height above sea level |
| `vis_sm` | How far you can see at ground level, in statute miles. `10` means 10 or more. Left out when not reported |

- Cover is `FEW`, `SCT` (scattered), `BKN` (broken: more than half the sky) or `OVC` (overcast: all of it). When fog or snow hides the sky,
  it's `OVC` at the height you can see up to.
- An empty `layers` means clear, but many automatic stations only look up to 12,000 ft.
- Stations that didn't report on the sky are left out.

### Satellite cloud cover

When there's a scan from the last 15 minutes, the answer also has `sat`: live cloud cover from the GOES-East satellite (NOAA's ABI Cloud
Cover Layers product, a new scan every 5 minutes, day and night), on a 0.1° grid covering the same circle.

```json
"sat": { "t": 1798035070, "north": 42.4, "west": -75.9, "step": 0.1, "nx": 44, "ny": 34,
         "bands_ft": [0, 5000, 10000, 18000, 24000], "cover": "AAAA...", "attribution": "NOAA GOES-East ABI Cloud Cover Layers" }
```

| Field | Meaning |
|---|---|
| `t` | When the scan started, in seconds since 1970 |
| `north`, `west` | The northern and western edges of the first cell, in degrees |
| `step`, `nx`, `ny` | Cell size in degrees, and how many cells across and down |
| `bands_ft` | The bottom of each height band, in feet above **sea level**. The last band goes to the top of the sky |
| `cover` | Base64 of `nx` × `ny` bytes for each band, band by band, rows north to south and west to east: the percent of the sky covered by cloud in that band, 0 to 100. 255 means no reading |

- It comes from cloud tops seen from above, so it says which band cloud is in but not where its base is. Airport reports give bases.
- Cells the satellite can't see well (far west, low sun angles for some cloud types) are 255.

## Weather at a point

`/v2/weather/{lat}/{lon}` reads every MSCLO product at one place and returns JSON: the surface weather, the sky, radar at each height, winds
aloft, a plain-English `summary`, and a forecast for the next two days. It covers the lower 48 and works when the traffic feed is down.

**It's an estimate.** The conditions are extrapolated by a model from nearby data and may be incorrect. They're not for real-world flight
planning or safety decisions. Every answer says so in `notice`: show it wherever people see the report.

This made-up example leaves out most of the levels:

```json
{
  "lat": 47.6, "lon": -122.3, "elev_ft": 115, "now": 1798399852,
  "summary": "47 °F, feels like 44. Light rain. Mostly cloudy, ceiling about 3,900 ft. Wind from the southeast at 5 kt. Visibility 6 miles.",
  "notice": "Estimated conditions, extrapolated by a model from nearby data. May be incorrect. Not for real-world flight planning or safety decisions.",
  "surface": { "temp_f": 47, "feels_like_f": 44, "dew_point_f": 40, "humidity_pct": 78, "pressure_mb": 1021.0, "altimeter_inhg": 30.15,
               "pressure_altitude_ft": -100, "density_altitude_ft": -810, "density_altitude_dry_ft": -920,
               "wind": { "kt": 5, "dir": 146 }, "feel": "cool", "hug": 9, "hug_word": "decent", "time": "2026-12-27T19:30:29Z",
               "visibility_mi": 6, "visibility_from": { "id": "KBFI", "nm": 3.3, "t": 1798397580, "wx": "-RA" } },
  "sky": { "cover_pct": 88, "ceiling_ft_agl": 3900, "ceiling_from": { "id": "KBFI", "nm": 3.3, "t": 1798397580, "layers": [["BKN", 3900]] },
           "layers": [ { "cover": "BKN", "pct": 88, "base_ft_msl": 4100, "top_ft_msl": 27100, "base_ft_agl": 4000, "top_ft_agl": 27000 } ],
           "time": "2026-12-27T19:21:18Z", "carried_min": 12 },
  "radar": { "dbz": 23, "max_dbz": 23, "precip": "light rain", "echo_top_ft_msl": 4900, "time": "2026-12-27T19:28:36Z",
             "profile": [ { "ft_agl": 1500, "ft_msl": 1600, "dbz": 22 }, { "ft_agl": 3200, "ft_msl": 3300, "dbz": 23 } ] },
  "aloft": { "levels": [ { "ft_msl": 2500, "ft_agl": 2400, "mb": 925, "kt": 19, "dir": 186, "temp_c": 5 } ],
             "time": "2026-12-27T21:00:00Z", "run": "2026-12-27T12Z" },
  "forecast": { "run": "2026-12-27T12Z", "every_h": 3, "attribution": "NOAA/NCEP GFS (NOAA Open Data Dissemination on AWS)",
                "hours": [ { "t": 1798405200, "temp_f": 45, "wind": { "kt": 8, "dir": 170 }, "gust_kt": 15, "cover_pct": 100,
                             "precip": "light rain", "precip_in": 0.05 } ] },
  "rainfall": { "rain_24h_in": 0.42, "radar_24h_in": 0.37, "mostly_snow": false, "from": 1798308000, "time": 1798394400 },
  "missing": [], "loading": [], "attribution": "NOAA/NWS (METARs, MRMS radar, GOES-East/West, GFS)."
}
```

| Field | Meaning |
|---|---|
| `lat`, `lon` | The point, rounded to 0.1° |
| `elev_ft` | The ground's average height over that 0.1° cell. On a mountainside it can be well off the exact spot's |
| `surface` | From the [national maps](#endpoints), at `elev_ft`. `wind.dir` is where the wind comes from, in degrees true; left out when it's calm |
| `pressure_altitude_ft`, `density_altitude_ft` | At `elev_ft`, from `altimeter_inhg` and `temp_f`. Density altitude counts the humidity (from `dew_point_f`); `density_altitude_dry_ft` is for dry air, as E6Bs and most aircraft manuals work it out, and is a little lower |
| `visibility_mi`, `visibility_from` | The nearest station's newest report, within 86 nm: `10` means 10 or more. `t` is when it reported, `wx` its weather codes |
| `sky.layers` | Cloud above the ground, bottom to top, from the [3D clouds](#3d-clouds): `FEW`, `SCT`, `BKN` or `OVC`, the percent of the sky covered, base and top. Heights are coarse (about 1,600 ft). The satellite picture at `time` is carried `carried_min` minutes along the clouds' [measured motion](#the-loop), to now |
| `ceiling_ft_agl` | The lowest `BKN` or `OVC` cloud, from the nearest station within 30 nm (`ceiling_from`, with its own `layers` in feet above it), or from `layers` when there's none. `null` means no ceiling. It can differ from `layers`, and is the better of the two near the ground |
| `radar.profile` | The strongest echo at each height above the ground within the 0.1° cell, up to 62,300 ft. `0` means no echo **or no radar coverage**: far from a radar the lowest heights are often empty |
| `radar.dbz`, `max_dbz` | The strongest echo in the lowest 5,000 ft, and at any height |
| `radar.precip` | `none`, `aloft` (it isn't reaching the ground), or `light`, `moderate` or `heavy` with `rain`, `snow` or `rain or snow`, judged by the surface temperature |
| `echo_top_ft_msl` | The highest echo of 18 dBZ or more, or `null` |
| `aloft.levels` | Wind and temperature at seven pressure levels, without the ones under the ground. `time` is the hour the model gives them for |
| `forecast.hours` | **A forecast**, unlike everything above, which is about now: every 3 hours for 48 hours, from NOAA's GFS model run `run`. In the first 3 hours, `cover_pct` leans on the clouds there are now, carried along their measured motion. `t` is in seconds since 1970. `precip` and `precip_in` (inches of water) cover the 3 hours up to `t`. The model's cells are about 25 km across, so it says when showers are likely around, not when one hits |
| `category` | The same values again, grouped by kind and given in every unit. See [Every unit](#every-unit) |
| `rainfall` | Rain and melted snow over the 24 hours from `from` to `time` (seconds since 1970), in inches of water: `rain_24h_in` from radar corrected with gauges, `radar_24h_in` from radar alone. About an hour and a half behind. `mostly_snow` means more than half of it fell as snow. The same numbers as the `rain-24h` maps |
| `missing`, `loading` | The parts left out because there's no data, and the parts still on their way (`surface` can have visibility before the rest): ask again in a few seconds |

Heights ending in `_msl` are feet above sea level; `_agl` is feet above the ground at the point. A field is left out when it isn't known.
Outside the lower 48 it's a `404`; before any product has arrived, a `503`.

### Every unit

`category` holds the report's values grouped by what they are, then where, with each one in every unit the
[weather page](https://arkturis.com/weather/) offers. It says the same as the fields above, which aren't going away. Values made up here:

```json
"category": {
  "temp": {
    "surface": { "F": 72, "C": 22.2, "K": 295.37, "meV": 25.45 },
    "alt": [ { "ft_msl": 2500, "ft_agl": 2400, "F": 41.0, "C": 5.0, "K": 278.15, "meV": 23.97 } ],
    "forecast": [ { "t": 1798405200, "F": 66, "C": 18.9, "K": 292.04, "meV": 25.17 } ]
  },
  "wind": {
    "surface": { "dir": 204, "kt": 5, "mph": 5.8, "kph": 9.3, "bft": 2 },
    "alt": [ { "ft_msl": 2500, "ft_agl": 2400, "dir": 186, "kt": 19, "mph": 21.9, "kph": 35.2, "bft": 5 } ]
  }
}
```

`surface` is at the ground, `alt` goes up from there, and `forecast` goes forward in time (`t`). A part is left out when it isn't known.

| Category | Parts | Values |
|---|---|---|
| `temp` | `surface`, `alt`, `forecast` | `F`, `C`, `K`, and `meV`: the temperature as an energy, kT, in milli-electronvolts |
| `feels_like`, `dew_point` | `surface` | The same units |
| `humidity` | `surface` | `pct` |
| `wind` | `surface`, `alt`, `forecast` | `kt`, `mph`, `kph` (km/h), `bft` (Beaufort force, 0 to 12), and `dir`. `forecast` has a `gust` in the same units |
| `pressure` | `sea_level`, `alt` | `mb`, `inHg`, `kPa`, `bar`, `inWC` (inches of water) |
| `visibility` | `surface` | `mi`, `km`, `nmi`. `or_more` is true at 10 miles, which means 10 or more |
| `cloud` | `surface`, `alt`, `forecast` | `pct` of the sky. Each layer in `alt` has its `cover` and its base and top (`base_agl`, `top_msl` and so on) in `ft` and `m` |
| `precip` | `surface`, `alt`, `forecast` | `kind` and `dbz` now, `dbz` at each height, and `kind`, `in` and `mm` in the 3 hours up to `t` |
| `rainfall` | `surface` | `in` and `mm` over the last `hours` (24), and `mostly_snow` |
| `height` | `ground_msl`, `ceiling_agl`, `pressure_altitude`, `density_altitude`, `density_altitude_dry` | `ft`, `m`. No `ceiling_agl` means no ceiling, or that it isn't known |

`tools/score_point.py` checks the report against measurements that didn't go into it.

## 3D weather radar

`/v2/storms/{lat}/{lon}/{nm}` returns the newest scan of the National Weather Service's MRMS radar mosaic as a block of cells. `nm` is rounded
up to 30, 60, 100 or 150. `/v2/storms/us` returns the whole lower 48 in 0.1° cells and 1 km layers. Both work when the traffic feed is down.

The answer is binary: a 4-byte little-endian length, a JSON header of that length, then one byte per cell. Each byte is reflectivity in dBZ, and
0 means no echo **or no radar coverage**. Cells run west to east, then north to south, then bottom to top.

| Header field | Meaning |
|---|---|
| `nx`, `ny`, `nz` | Cells in each direction. Empty layers at the top are left off |
| `north`, `west` | Centre of the first cell, in degrees |
| `step` | Cell size in degrees: 0.01 up to 60 nm, 0.02 above that (each cell keeps the strongest echo in it), 0.1 for `us` |
| `z0`, `dz` | Height of the lowest layer and the spacing, in km above sea level |
| `time` | When the scan was made (UTC). Scans older than 20 minutes aren't served |
| `max_dbz` | The strongest echo in the block |

The server downloads radar only while someone is asking for it. The first request usually gets `503` with `"loading": true`; ask again every few
seconds. A `503` without `loading` means radar is unavailable, and a `404` means the point is outside the mosaic.

## 3D clouds

*Have you consulted MSCLO?* MSCLO (Mesoscale Satellite Cloud Layer Observations) is a 3D picture of the clouds, rain and snow over the
lower 48, rebuilt every 5 minutes from three live sources:

- **GOES-East and GOES-West satellites** ([ABI Cloud Cover Layers](https://www.star.nesdis.noaa.gov/goesr/product_cp_cloudlayers.php)):
  how much of each cell is cloudy between the surface and 5,000 ft, 5,000-10,000, 10,000-18,000, 18,000-24,000 and above 24,000 ft above
  sea level, day and night, plus how high the cloud tops are. The two satellites are blended, each counted by how straight down it looks,
  so the West is seen by GOES-West and the East by GOES-East. Each band is placed over the ground under it: a cloud 9 km up over Seattle
  appears about 25 km out of place from GOES-East, and that shift (parallax) is removed.
- **Airport reports** ([Cloud reports](#cloud-reports)): satellites see the tops of clouds, not their bases. Within about 60 km of an
  airport, the air below its lowest reported base is cleared, as high as the station can see (12,000 ft above automated stations), and
  each reported layer is drawn from its base even where a higher deck hides it from space. Nearer airports count more.
- **Radar** ([3D weather radar](#3d-weather-radar)): the rain and snow inside the cloud and falling out of it.

`/v2/clouds/us` returns the whole grid (about 1 MB compressed). `/v2/clouds/3d/{lat}/{lon}/{nm}` returns the cells around a point; `nm` is
rounded up to 30, 60, 100 or 150. Both work when the traffic feed is down.

The answer is binary, laid out like the radar's: a 4-byte little-endian length, a JSON header of that length, then **two planes** of one byte
per cell, each running west to east, then north to south, then bottom to top:

1. `cloud`: cloud fraction in percent, 0 to 100. 255 means no satellite data.
2. `dbz`: radar reflectivity in dBZ. 0 means no echo or no radar coverage.

| Header field | Meaning |
|---|---|
| `nx`, `ny`, `nz` | Cells in each direction. The grid is the same as `/v2/storms/us`'s |
| `north`, `west` | Centre of the first cell, in degrees |
| `step` | Cell size in degrees: 0.1 |
| `z0`, `dz` | Height of the lowest layer (0.5 km) and the spacing (0.5 km), above sea level. A cell reaches `dz/2` below and above its height; the lowest reaches down to sea level |
| `planes`, `no_data` | `["cloud", "dbz"]`, and the cloud value for no data (255) |
| `time` | When the oldest of the satellite pictures used was taken (UTC). Pictures older than 20 minutes aren't served |
| `satellites` | The time of each satellite's picture |
| `radar_time` | When the radar scan was made, or `null` if the radar was left out |
| `airports` | How many airport reports shaped the picture |
| `max_dbz`, `attribution` | The strongest echo, and the data credit to show |

Cloud below the ground (in the mountains, the lowest band can be under the surface) isn't removed: draw terrain over it. The satellite bands
are coarse (10 km, and a whole band's height), so treat the picture as a sketch of where cloud probably is, not an observation of each cell.

Like the radar, the server builds the picture only while someone is asking for it. The first request usually gets `503` with `"loading": true`;
ask again every few seconds. MSCLO has its own site, `https://msclo.arkturis.com`, with the
[full MSCLO API reference](https://msclo.arkturis.com/apidocs).

An area's answer is only a piece of the national one (the cells from `north`, `west` onwards), so if you show several areas, fetch the
national picture once and cut the areas out yourself.

### The loop

The server keeps the national picture from every satellite scan of the last eight hours (about one every 5 minutes, so about 96) and works out how the
weather is moving from them. `/v2/clouds/us/frames` lists them:

```json
{"frames": [{"id": "20261225T1931Z", "time": "2026-12-25T19:31:17Z", "radar": true}, ...],
 "motion": {"nx": 70, "ny": 35, "north": 54.45, "west": -129.45, "step": 1.0, "heights_km": [1.5, 5, 9], "scale": 0.5, "dx": "base64", "dy": "base64"},
 "motion_time": "2026-12-25T21:01:17Z", "forecast_min": 60, "backfilling": 0, "now": 1798232797}
```

- `frames`: oldest first. `radar` is false for a picture built without a radar scan.
- `/v2/clouds/us/at/{id}` returns that picture, in the same format as `/v2/clouds/us`. A picture never changes, so it's sent with
  `Cache-Control: max-age=86400`. It's `404` once it's older than eight hours.
- `motion`: how fast the weather is moving, at three heights (low, below 3 km; middle, 3 to 7 km; high, above 7 km), on a 1° grid whose
  first cell centre is `north`, `west`. `dx` and `dy` are base64 signed bytes, laid out height, then north to south, then west to east;
  multiply by `scale` for 0.1° cells an hour, eastward (`dx`) and southward (`dy`). Where there's no weather to follow, the speed is
  borrowed from nearby. `null` until two pictures 4 or more minutes apart exist.
- To show a moment between two pictures, move each along the motion to that moment and blend them. To look ahead, move the newest
  picture forward (`forecast_min` is how far ahead it's sensible to go): storms that grow, fade or turn won't show it.
- `backfilling`: past pictures the server is still building from NOAA's archives, after a restart.

### Reading it from object storage

When the server has object storage set up, it also publishes its national pictures to a public bucket, and you can read them from there
without asking the server at all:

| Object | Same as | Cache-Control |
|---|---|---|
| `msclo/storms-us.bin.gz` | `/v2/storms/us` | `max-age=60` |
| `msclo/clouds-us.bin.gz` | `/v2/clouds/us` | `max-age=60` |
| `msclo/frames.json` | `/v2/clouds/us/frames` | `max-age=30` |
| `msclo/maps/{name}.bin.gz` | `/v2/maps/us/{name}` | `max-age=300` |
| `msclo/frames/{id}.bin.gz` | `/v2/clouds/us/at/{id}` | `max-age=86400, immutable` |

Arkturis's bucket is `https://arkturis-msclo.us-east-1.linodeobjects.com/`. The objects are stored gzipped with `Content-Encoding: gzip`, so
browsers unpack them on their own; other clients may get the gzipped bytes. Web pages on any site can read them (CORS). Check `time` in the
header (or `now` in `frames.json`): if the server stops publishing, the files stay where they are, getting older.

## Errors

Errors are JSON with a `msg`, except the rate limit, which is answered by the web server in front with its own HTML page.

| Status | Meaning | What to do |
|---|---|---|
| `400` | A bad coordinate, box or `lead` | Fix the request |
| `403` | A method other than `GET` or `OPTIONS` | Use `GET` |
| `404` | No such endpoint | Check the path |
| `429` | You're over the [rate limit](#limits-and-good-manners) | Wait a few seconds, and longer each time it happens |
| `500` | Something broke | Try again later |
| `502`, `504` | The server is restarting or overloaded | Try again in a minute |
| `503` | No traffic feed newer than 15 minutes, or no cloud reports yet | Try again in a minute |

An aircraft that isn't in the feed is **not** an error: you get `200` with an empty `ac`.

## Limits and good manners

- **5 requests a second for each IP address**, with bursts of up to 20.
- **Asking more than once every 5 seconds gains nothing** for traffic, since forecasts are remade that often. With `path=1`, every 10 seconds is
  plenty. For clouds, ask every 5 minutes.
- Ask once for an area rather than once per aircraft. For several aircraft, put them in one request.
- For the whole country, use one `/v2/all` instead of tiling points.
- Accept gzip, which makes answers several times smaller.
- Send a `User-Agent` that names your project. Leave out anything personal.

This runs on one small server that somebody pays for out of pocket. There's no uptime promise, and things may change. To slow down bulk scrapers without
accounts or tracking, a small [proof-of-work step](proof-of-work.md) is being considered; it isn't in place, and nothing here needs it.

## Privacy

- Locations are rounded to 0.1° (about 11 km) as soon as a request is read.
- No access log is written, by this server or by the web server in front of it, and your IP address isn't passed on to this program. The
  web server holds it briefly in memory to apply the rate limit.
- To decide where to look for aircraft, the server keeps the name of a circle 500 nm across and a time. It never keeps coordinates.
- For the status page, the server counts how many requests of each type (point, hex, clouds and so on) arrive each hour, for 24 hours.
  That's all it keeps about them: no time finer than the hour, no location, address or anything else. See exactly what it collects, live,
  at [msclo.arkturis.com/status](https://msclo.arkturis.com/status),
  and the raw data at [msclo.arkturis.com/v2/status](https://msclo.arkturis.com/v2/status).
- No cookies, accounts, analytics or history. Each new set of forecasts overwrites the last.
- Your requests aren't passed on to adsb.lol, the FAA or the National Weather Service.
- Aircraft on the FAA's **LADD** list, whose owners asked not to be shown publicly, are left out of everything.

The code is all in this repository, so you can check. It follows [this manifesto](https://bradploeger.com/manifesto/).

## Data terms

| Source | Terms |
|---|---|
| ADS-B positions: [adsb.lol](https://adsb.lol) | [Open Database License (ODbL) 1.0](https://opendatacommons.org/licenses/odbl/1-0/) |
| More ADS-B positions, when `attribution` names it: [ADSBItalia](https://adsbitalia.it) | [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/): credit "ADSBItalia (adsbitalia.it)", non-commercial use only, share alike |
| Flight plans, routes and radar positions: FAA SWIM | May be shared in derived form. Don't present it as FAA data or use it for operations that affect the National Airspace System, and respect the LADD list |
| Cloud reports: NOAA/National Weather Service | U.S. public domain. Credit is appreciated, and don't suggest NWS endorses you |
| Satellite clouds: NOAA GOES-East and GOES-West, via NOAA Open Data on AWS | U.S. public domain. Credit NOAA, and don't suggest NOAA endorses you |
| Radar: NOAA/NWS MRMS, via NOAA Open Data on AWS | U.S. public domain, as above |

What the ODbL asks of you, in short (the license itself is what counts):

- **Give credit** wherever people see the data or something made with it. For example: "Contains information from adsb.lol, which is made available under the
  Open Database License (ODbL)", with links to both.
- **Share alike:** if you publish a database built from this one, offer it under the ODbL too.
- **Keep it open:** don't lock it up with technical measures unless you also offer an unlocked copy.

The traffic database served here is offered under the ODbL for the same reason. When `attribution` also names ADSBItalia, the positions
that came from it stay under CC BY-NC-SA 4.0, so don't use those answers commercially. `/v2/all?path=1` returns all of it, and this repository holds the
method that makes it.

## Run your own

The [README](../README.md) covers setup. You need Python 3.9 or later, an adsb.lol connection and, for forecasts, your own FAA SWIM account. Once it's
running, try `curl http://127.0.0.1:8090/health`.

Found a mistake, or want something added? [Open an issue](https://github.com/bradploeger/aircraft-position-forecaster/issues).
