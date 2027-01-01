# MSCLO: aircraft position forecaster and live weather

MSCLO stands for Mesoscale System for Coordinate-Linked Outlooks. *Pronounced "Miss Cleo".*

Forecasts aircraft positions over the lower 48 and about 200 miles into Canada and Mexico up to 30 minutes ahead, from adsb.lol ADS-B data and,
optionally, FAA SWIM flight data. Feeds [Airspace 3D](https://bradploeger.github.io/tools/airspace/) and SkyTag
through `https://msclo.arkturis.com`. The old address, `https://ads-b.arkturis.com`, gives the same answers for now and will be retired.

| File | What it does |
|---|---|
| `adsb_forecaster.py` | Polls the whole area from adsb.lol in one request, evenly through the day (250 NM circles over the lower 48 as a fallback), tracks every aircraft, forecasts paths from FAA route data, detects landings, filters LADD aircraft, writes `feed.npz` (numpy arrays) every 5 s |
| `adsbitalia.py` | A second source of ADS-B positions, [ADSBItalia](https://adsbitalia.it), off unless switched on ([below](#adsbitalia)) |
| `tools/check_adsbitalia.py` | Shows what ADSBItalia sends and how much of the US it covers, next to our own feed |
| `swim_ingest.py` | FAA SWIM (SCDS) ingest: SFDPS and TFMS flight plans, routes, assigned altitudes and radar positions; NASR fix/airway lookup |
| `anon.py` | The public aircraft ids: a hash with a secret salt that changes at 4 am Eastern every day ([below](#who-an-aircraft-is)) |
| `layers.py` | MSCLO Traffic (`/v2/traffic`): FAA flights and ADS-B aircraft as two separate layers, and the matching that puts ADS-B aircraft on their flight plan routes |
| `clients/msclo-traffic.js` | Reference client for MSCLO Traffic: works out every position on the viewer's device |
| `acars.py` | Reads the routes aircraft send over ACARS and VDL2 (used by the replay tool so far, not live) |
| `tools/replay_history.py` | Scores MSCLO Traffic on real flights, from adsb.lol's ADS-B and ACARS history |
| `ladd.py` | Drops aircraft on the FAA's LADD list from the FAA data as it arrives, with a log. Run it on its own to see the figures |
| `status.py` | The status page for the forecaster and MSCLO, served by `feed_server.py` at `/status` |
| `circles.py` | The 21 query circles, the 19 hub terminal areas, and the demand file shared by the other two |
| `feed_server.py` | HTTP API over `feed.npz`, in the adsb.lol v2 format (`/v2/point/...`, `/v2/box/...`, `/v2/all`, `/v2/id/...`, `/health`; `?path=1`, `?lead=`) |
| `clouds.py` | Airport cloud reports from the National Weather Service, for SkyTag's "above clouds" check. Run it on its own to test the download |
| `satclouds.py` | Live cloud cover by height band from the GOES-East satellite, added to the cloud reports. Needs h5py. Run it on its own to test the download |
| `storms.py` | 3D weather radar from the National Weather Service's MRMS mosaic, for the website's 3D views. Run it on its own to test the download |
| `tempmodel.py`, `data/temperature-model.json` | Our own model of how temperature changes with the ground, for the temperature-at-elevation map, and its weights |
| `maps.py`, `aloft.py` | The national surface maps from airport reports (temperature, wind, visibility and the rest), and winds aloft from the GFS model |
| `vapor.py` | Water vapor overhead (precipitable water) from GOES-East and GOES-West where it's clear, and the GFS model elsewhere. Needs h5py and eccodes. Run it on its own to test the downloads |
| `rainfall.py` | The last 24 hours of rain and melted snow: radar corrected with about 7,000 gauges, scored by `tools/score_rain.py` |
| `forecast.py` | The next two days at the ground from the GFS model, every 3 hours, for the point report. About 340 MB of downloads a day; `--no-forecast` turns it off |
| `point.py` | The weather at a point, `/v2/weather/{lat}/{lon}`: every MSCLO product read at one place, with radar at each height. An estimate, and every answer says so |
| `area.py` | The area covered, weather and aircraft: the lower 48 and at least 200 miles into Canada and Mexico |
| `tools/score_clouds.py` | Scores moving the clouds: still, measured motion, winds aloft and the GFS model, against the satellite pictures 15 minutes to 3 hours later |
| `units.py` | The point report's values by category, each in every unit (milli-electronvolts and Beaufort too): `category` in `/v2/weather` |
| `tools/score_point.py` | Scores the point report against airports held back from it, the weather they saw, aircraft reports, and any other network's stations given as a CSV |
| `goes.py` | GOES-East and GOES-West cloud layers: download, decoding, fixed-grid reprojection with parallax removed, and merging, for `cloud3d.py` (`satclouds.py` stays GOES-East only, as served in `/v2/clouds`) |
| `cloud3d.py` | MSCLO, the 3D clouds, rain and snow at `/v2/clouds/us`: satellite cloud layers, airport cloud bases and MRMS radar in one volume, and the two-hour loop. Run it on its own to build one |
| `motion.py` | How the weather is moving, from two pictures of the loop (block matching at three heights) |
| `memory.py` | Keeps `feed_server.py` small enough for a 1 GB server: the products take turns building, and freed memory goes straight back to the system |
| `objstore.py`, `publish.py` | Object storage (S3 compatible, such as Linode's): publishes the national pictures and the loop for viewers to read from the bucket |
| `deploy/` | systemd units, the nginx location block, and a WireGuard script for an adsb.lol feeder (below) |
| `tools/fit_temperature.py` | Chooses the temperature model's weights from a year of airport and climate station readings, and scores it on days and stations it never saw |

**Using the API?** See the [API guide](https://msclo.arkturis.com/apidocs) for every endpoint and field, with examples, limits, privacy and data terms, or the
[OpenAPI description](docs/openapi.yaml).

## Setup

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt
cp swim_config.example.json swim_config.json   # add your SCDS credentials; never commit this file
chmod 600 swim_config.json
```

Data the repo doesn't include (it's large or updated monthly):

- **`nasr/`**: the FAA 28-day NASR subscription, CSV edition, unzipped. Used for route expansion and runway
  ends (landing detection). Replace every 28 days.
- **`industry_ladd.txt`**: the FAA IndustryLADD list. Update within five business days of each monthly release
  ([below](#ladd-aircraft)). A new one is picked up within a minute, without a restart. Never commit it.
- **`aircraft_db.sqlite`** is downloaded automatically (tar1090-db) and refreshed weekly.

Run with `python3 adsb_forecaster.py` and `python3 feed_server.py --feed feed.npz --port 8090`
(each has `--help`). With an adsb.lol key, put `ADSBLOL_API_KEY=...` and `ADSBLOL_DAILY_BUDGET=1000` (the key's quota) in
`/etc/adsb-forecaster.env` (mode 600); the systemd unit reads it. Never commit the key.

If adsb.lol rejects the key (HTTP 401), the forecaster switches to `ADSBLOL_FALLBACK_KEY` if one is set
(`ADSBLOL_FALLBACK_BUDGET`, default 1000), then to no key (500 a day), and tries the rejected key again every
hour. Each key's queries are counted separately. So with a feeder key as the main key:

    ADSBLOL_API_KEY=<feeder key>
    ADSBLOL_DAILY_BUDGET=7200
    ADSBLOL_FALLBACK_KEY=<1,000-a-day key>

## ADSBItalia

[ADSBItalia](https://adsbitalia.it/data-access/) can be used beside adsb.lol. In `/etc/adsb-forecaster.env`:

    ADSBITALIA=1
    ADSBITALIA_API_KEY=<key>
    ADSBITALIA_INTERVAL_S=10

It answers one 250 NM circle per request, so the forecaster asks about the circles people are looking at, in turn, one
every `ADSBITALIA_INTERVAL_S` seconds (10 if not set, at least 1). With all 21 being viewed that's each one every 3.5 minutes.
Nobody looking means no requests.

- Its aircraft pass the same LADD split as adsb.lol's, and count as ADS-B, never as FAA data.
- adsb.lol's 20 s rule and daily quota aren't affected. Fresher positions do lower the age sum, so adsb.lol's queries move to
  where they help more.
- If it fails, the forecaster waits 1 minute, then up to 15, or an hour if the key is refused, and carries on with adsb.lol alone.
  Without `ADSBITALIA=1` it's never contacted.
- While it's on, every `attribution` in the traffic answers credits it, and `/status` shows its requests and how many
  aircraft it adds now: those it reported in the last 5 minutes that weren't in adsb.lol's last answer. LADD aircraft aren't counted.

Before switching it on, see what it sends and how much of the US it covers. This takes about a minute, and prints counts only,
never the key or a position:

    sudo python3 -B tools/check_adsbitalia.py --env /etc/adsb-forecaster.env

## Feeding adsb.lol from another address

adsb.lol recognises feeders by IP address. `deploy/adsb-feed-tunnel.sh` makes a Raspberry Pi receiver's feed
arrive from the server's address, over WireGuard. Only adsb.lol's feed ports use the tunnel; everything else on
the Pi keeps its normal connection. Allow the tunnel's UDP port (51820) in the server's firewall, then:

```bash
sudo bash adsb-feed-tunnel.sh server                  # on the server; writes feed-tunnel.conf
sudo bash adsb-feed-tunnel.sh pi feed-tunnel.conf     # on the Pi, with that file copied over
```

`feed-tunnel.conf` holds a private key: delete both copies afterwards, and never commit it.
`sudo bash adsb-feed-tunnel.sh uninstall` removes the tunnel from either machine.

## Saving adsb.lol queries

adsb.lol allows 500 queries a day without a key (more with a feeder or sponsor key).

### The whole country in one query

adsb.lol's re-api answers a box query, `https://api.adsb.lol/re-api/?box=22.5,52.5,-129.5,-62.5&jv2` (south, north,
west, east), with every aircraft in it in the same layout as its v2 API. The lower 48 alone is about 7,500 aircraft,
3.7 MB, or 570 KB compressed. It counts as one query, like one circle.

The queries are timed to keep the **sum of position ages** across all aircraft as low as the daily quota
allows. Data is ranked ADS-B first, then a radar fix from SWIM, then a flight-plan or dead-reckoning
projection:

- A position's age counts from its last ADS-B fix, or from its last radar fix plus radar's equivalent age
  (below). Between fixes, the age keeps growing while the position is projected.
- Only aircraft in the last answer count, since those are the ones a query can refresh.
- The forecaster adds up the age-seconds (the age sum, integrated over time) since the last query, and
  sends the next one when they reach a threshold. With n aircraft ageing, a gap of d seconds collects
  n d²/2 age-seconds, and for a fixed number of queries the total is least when every gap collects the
  same amount. So queries come in proportion to the square root of traffic. That's about 8% less total age
  than spacing them evenly, or in proportion to traffic, which come out the same. Radar coverage slows the
  age sum, so it also stretches the gaps.
- The threshold is set after each query from the queries left today and a curve of how fast the age sum
  grows at each hour of the UTC day. The curve starts from the server's usual daily traffic shape (lowest
  around 5 am Eastern), learns from what it measures, and is saved with the forecaster's state.
- Queries not sent while nobody was looking, or across a restart, speed up the rest of the day, and the day
  never goes over quota.
- One query of the quota is kept spare, and the last of the rest goes out at 23:59:55 UTC, 5 s before the count
  resets: with 1,000 a day, that's number 999.
- If so many are left that they only just fit in 22 s apart (20 s, plus slack for slow moments), they go out even with nobody looking, so none are
  wasted. With 1,000 a day and nobody looking all day, that starts about 17:54 UTC. A quota above 4,320 can't be
  used up 20 s apart, so with one the forecaster polls every 20 s all day.

With 1,000 a day: about every 67 s through the Eastern afternoon, every 90 s at 11 pm, every 171 s at
5 am. Queries are never further apart than 15 minutes while enough are left, and a failed query is retried after a
normal gap. Apart from using up the quota, queries only go out while anyone has requested traffic in the last
15 minutes.

**No two requests to adsb.lol are ever less than 20 s apart**, whatever they are: box or circle, retries, another
key, or after a restart. The time and today's counts are written to `last_request.json` before each request. If
that file is missing at startup, the first request waits 20 s.

`--box-every SECONDS` fixes the spacing instead.

### Bad data in the error model

Forecasts are scored when an aircraft is seen again. Two kinds of samples are left out, so that a few bad
reports can't swamp the figures:

- **Impossible speed**: getting from the old fix to the new one, or to the forecast, takes more speed than that
  type of aircraft has, with 1 NM to spare for position and timing errors. The limits are over the ground, so
  they leave room for a tailwind (`GS_LIMITS`): 200 knots for light singles such as a Cessna 172, 220 for
  helicopters, 300 for fast piston singles and piston twins, 500 for turboprops, and 700 (`MAX_GS_KT`) for jets
  and every type not listed. With no type, the ADS-B category picks out helicopters, gliders and ultralights.
  A few jets carry the wrong type (a "helicopter" at 43,000 ft); their samples are skipped too.
- **Over 5 sigma off** (`ErrorModel.MAX_SIGMA`), by the figure learned for that phase and age, which counts as no
  less than the built-in starting value. If more than 2% of recent samples are that far off, they're kept: then
  it's the forecasts that got worse, and the figure has to show it.

Only the sample is skipped: the aircraft stays in the feed with its new position. The status page counts skipped
samples per phase. Aircraft that report no speed get it from their last two fixes, or keep their last known
speed when those are under 5 s apart, out of order or would mean more than 700 knots.

### Two aircraft under one address

FAA data sometimes gives two flights the same ICAO address, or two aircraft the same callsign (`TFC`), and one
track would jump between them. A radar fix that the tracked aircraft couldn't have reached at 700 knots, with 30 NM
to spare (`SAME_PLANE_NM`) because some FAA positions are late, belongs to another aircraft. Whichever has the better
claim keeps the address: first the one broadcasting it on ADS-B, then one whose callsign is that airframe's
registration, then one whose flight plan has that airframe's type. The other is tracked by callsign, without the
address and the registration that came with it. If the address is on the LADD list, both stay hidden.

Inside the forecaster, every aircraft has an `id` made of its ICAO address, registration and type (`a1b2c3-N301DN-A321`). Registration and
type are mostly looked up by address, so they can't separate two aircraft by themselves: the check above does.

### ADS-B positions that can't be right

Now and then an old or garbled ADS-B position comes through looking new. One the aircraft couldn't have reached at
700 knots, with 5 NM to spare (`ADSB_JUMP_NM`; 30 NM when its last fix was radar), is held until a second report agrees
with it, and the aircraft carries on from its last good fix. A good report in between clears it. An airborne aircraft
repeating exactly the same position doesn't count as agreeing.

### What a radar fix is worth

When a SWIM radar fix arrives within 5 s of an ADS-B fix for the same aircraft, the forecaster measures how
far apart they are, with the ADS-B fix moved forward to the radar fix's time. ADS-B positions are good to
tens of metres, so that distance is the radar's error. Pairs more than 3 NM apart are skipped, as more
likely two aircraft mixed up than radar error. The mean squared error is kept per flight phase.

The error model already knows how forecast error grows with the age of an ADS-B fix, per phase. Radar's
equivalent age is the age at which that error matches the radar's: a radar fix 0.3 NM off, where ADS-B
forecasts drift 0.6 NM a minute, is worth an ADS-B fix 30 s old. That age is used both when choosing
between a radar fix and an ADS-B fix and when timing box queries. It's 15 s (`SWIM_PREFER_S`) until 100
pairs have been measured, uses all phases together until a phase has 100 of its own, and is never more than
2 minutes. It's saved with the forecaster's state and logged every 10 minutes with the error model.

The box query isn't part of adsb.lol's documented API, so it could change without notice. If it is
refused (HTTP 400, 403, 404, 405 or 410) or the answer has no aircraft list, the forecaster polls circles
as below for an hour, then tries the box again. A 429 backs off as usual and keeps the box. `--no-box`
keeps to circles.

### Circles

When polling circles, the forecaster only polls where someone is looking:

- `feed_server.py` notes the circle each `/v2/point` or `/v2/box` request falls in (for a request inside a hub's
  40 NM terminal area, the circle that holds that whole area; otherwise the circle centred nearest it) and writes
  `demand.json`. `/v2/all` and id/callsign lookups have no location, so each counts a
  little toward every circle.
- `adsb_forecaster.py` never polls a circle with no request in the last 15 minutes, however stale its
  traffic. Among the rest it picks the biggest uncertainty reduction, weighted by how much each circle is
  being viewed. With nobody looking, it makes no queries, except to use up
  the day's quota (above), when it picks among all circles.
- The daily budget (`--daily-budget`, default 500, counted per UTC day like adsb.lol) is spread over the
  rest of the day, with up to 20 sent 20 s apart when someone starts looking. Unused queries roll into later in the day.
- `--demand ""` turns demand weighting off and polls everywhere, as before.

`/v2/clouds` and `/v2/storms` requests don't count.

Both services must share a working directory (or pass matching `--demand` paths).

## Past the borders

**Aircraft:** the same box as the weather, still in one adsb.lol query, so nothing is checked less often. Ids, LADD and call signs work as
they do in the US. Forecasts need FAA data, so aircraft on an FAA flight plan can have them and the rest are shown where they were last
seen. If the box query is refused, the fallback circles cover the lower 48 only until it's accepted again.

The weather covers a box from 22.5 to 52.5 N and 129.5 to 62.5 W (`area.py`), so all the land within 200 miles of the lower 48. Checked on
30 December 2026, over the land in those 200 miles:

| | Canada | Mexico |
|---|---|---|
| Temperature, wind, dew point | everywhere but 0.3% | everywhere but 16%: no airport reports within 100 miles |
| Pressure, visibility | everywhere but 4% | everywhere but 16% |
| Clouds from satellites | everywhere but 1%, near 51 N in Ontario | everywhere |
| Radar | nearly everywhere: Canada's radars are in the mosaic | only near the border |
| Forecast, winds aloft, water vapor | everywhere | everywhere |

A part that isn't there is left out of the point report and named in `missing`. That includes the radar: no radar isn't the same as no rain.
Many of Canada's stations report only temperature, dew point and wind. At 41 Canadian airports held back that evening (`tools/score_point.py`) the
temperature was 1.9 F off on average, against 2.1 F at 468 in the US. There were only 3 to test in Mexico. The 24-hour rainfall has about 35
gauges in Canada, all told, so past the border it's nearly radar alone: at 38 Canadian volunteers' gauges on 26-28 December it was
0.15 inch off on average, against 0.10 at 2,414 in the US.

## 3D weather radar

`/v2/storms` downloads nothing until someone asks, then fetches the newest scan at most every 4 minutes until 10 minutes
after the last request. Each scan is about 30 MB to download, so a viewer watching costs roughly 0.5 GB an hour, however many
people are watching. Measured on one scan (December 23, 2026): 7 s of CPU, about 20 MB held in memory, and a peak of 270 MB while
loading. It needs Pillow (`venv/bin/pip install -r requirements.txt`); `--no-storms` turns it off.

## 3D clouds (MSCLO)

`/v2/clouds/us` and `/v2/clouds/3d/...` work like the radar: nothing is downloaded until someone
asks, then the newest GOES-East and GOES-West cloud layers and cloud tops (about 1.4 MB every 5 minutes) are merged with the airport reports
and the radar, until 10 minutes after the last request. Building one takes a few seconds. When `satclouds.py` already has the newest GOES-East file, that copy is used instead of a second download. It needs h5py; `--no-cloud3d` turns it off.
`deploy/nginx-msclo.conf` serves it under its own name, msclo.arkturis.com. Tests: `python3 -m unittest discover tests`.

It keeps the last eight hours of national pictures as a loop (`/v2/clouds/us/frames`), and `motion.py` works out how the weather is
moving from them, for smooth playback and an hour's look ahead in the viewer. After a restart, the gaps are filled from NOAA's archives.

**Object storage (optional, recommended).** With these in `/etc/adsb-forecaster.env`, the server publishes the national radar, the
national clouds and the loop to a public bucket (`publish.py`), so web pages read them from there and only close-up radar comes to this
server. The loop is also read back from the bucket after a restart. While it's set, the national pictures keep being built even when no
one asks this server for them.

```
MSCLO_S3_ENDPOINT=https://us-east-1.linodeobjects.com
MSCLO_S3_BUCKET=arkturis-msclo
MSCLO_S3_ACCESS_KEY=...
MSCLO_S3_SECRET_KEY=...
# MSCLO_S3_REGION=us-east-1     (only if it isn't the endpoint's first label)
```

The key needs read and write access to the bucket. The server turns on CORS for the bucket when it starts.

## Water vapor

`vapor.py` maps how much water vapor is in the air overhead, as precipitable water, every 15 minutes: `/v2/maps/us/water-vapor`, and
`vapor` in the point report. GOES-East and GOES-West measure it where the sky is clear. Under cloud, and where the satellites' quality flag
isn't good, it's the GFS model's, and every cell says which. The two aren't adjusted to each other, so a step at a cloud's edge isn't always real.
It keeps going on either one alone. It needs h5py for the satellites and eccodes for the model; `--no-vapor` turns it off.

The point report also turns it into the zenith wet delay: how much the vapor slows a GPS signal from straight overhead, as a distance. That's
Bevis et al.'s formula with the temperature at the ground, about 6.5 mm for each mm of water. For a satellite lower in the sky, multiply by
about 1 / sin(elevation). The map's cells are about 10 km wide and most vapor is in the lowest few km, so above about 15 degrees a signal passes
through the vapor within a cell or two: the map can't tell one satellite's direction from another's. When corrections come from a base
station close by, both ends have nearly the same delay and it cancels, so this matters most far from one.

Measured on the live server on one run (December 31, 2026, 7:41 PM Eastern scan): 2.2 s including the downloads, 78 KB, 39% of the map from satellites.
Where both answer, the satellites and the model differed by 0.2 mm typically and 0.1 mm on average. That shows they're read and placed correctly,
not how accurate they are: the satellite retrieval starts from a weather model's own moisture, so the two aren't independent. Neither has been scored against weather
balloons yet. `venv/bin/python vapor.py` prints these numbers again.

## Temperature at elevation

Most airports sit in valleys and on plains, so the temperature map has to work out how warm it is on the ground above them. A fixed
rate (the textbook's 3.6 °F per 1,000 ft) is often wrong: over 2026, the best single rate in the West ran from about 1.0 °F per 1,000 ft
at 8 AM Mountain time to 3.9 °F at 2 PM. `tempmodel.py` is our own model of it. The airports nearby set the level, and the model says
how a spot differs from them, from its height, the humidity, time of day, season, wind and cloud, whether it stands above or below the land
around it (cold air pools in valleys), and what NOAA's GFS model has for the air there.

`tools/fit_temperature.py` chose the weights on 45,109 readings, and scored the model on days and stations it never saw. Typical error, in °F, with
each station estimated at its own height:

| | Nearest airport | Airports alone, fitted (before) | This model |
|---|---|---|---|
| Climate stations, West | 4.71 | 3.40 | **2.80** |
| Climate stations, East | 1.84 | 1.70 | **1.57** |
| Held-back airports, West | 3.97 | 2.82 | **2.42** |
| Held-back airports, East | 2.01 | 1.69 | **1.57** |
| Fire-weather stations, West | 6.06 | 4.12 | **3.23** |
| Fire-weather stations, East | 2.35 | 2.03 | **1.92** |

The map gives the temperature at the average height of a 0.1° cell, so in the mountains it can be further off than this at any one spot. The model
needs eccodes and downloads GFS fields every few hours; without them, or with `--no-temp-model`, the map falls back to the airports alone.

## MSCLO Traffic

`/v2/traffic` sends each aircraft's last fix, speed and route, and the viewer works out where it is, as with the elements of an orbit
([API guide](https://msclo.arkturis.com/apidocs#msclo-traffic)). `layers.py` writes `layers.npz` every 10 s (`--layers`, empty = off). It keeps the FAA's data
and adsb.lol's apart until the end:

| | From | Holds |
|---|---|---|
| `FaaLayer` | SWIM only, after the LADD filter | Newest radar fix and the flight plan route ahead |
| `AdsbLayer` | adsb.lol only | Newest ADS-B fix. Never a route, airport or anything else from the FAA |
| `Links` | Both | Which aircraft flies which plan. Sent as a table of its own |

**Matching.** A plan is a candidate if it has the aircraft's ICAO address or callsign. For an aircraft that sends no callsign, it's the
plan whose radar fix is within 1.5 NM, 500 ft, 20° and 40 kt of it, if there's exactly one. Then every fix votes. An ADS-B fix agrees when
it's within 8 NM of the route and 45° of its course; a radar fix agrees when it's within 3 NM and 30° of the ADS-B aircraft. Three in a row
put the aircraft on its route, and three against end the match. A fix that's off the route is moved in a straight line until the next one.
Privacy (PIA) addresses are never matched by position, since that would show who they are.

**Everything else** is a straight line at the last ground speed, shown only as long as an `observed` aircraft is.

**LADD aircraft** never get an FAA route, and are left out unless `SHOW_LISTED_AIRCRAFT=1` ([below](#ladd-aircraft)). Then they're added
from `AdsbOnly` after the matching, as straight lines.

**Arrivals and departures** in a route (`HONID.FROGZ5`) are filled in from NASR's `STAR_RTE.csv` and `DP_RTE.csv`. Without a runway, only the
part every runway shares is.

**Easing.** An aircraft starts off on its own track and settles onto its route over a few minutes (`ease`). Going straight for the next fix made
the first five minutes worse than a straight line.

**On real flights:** two hours of December 22, 2026 (18-20 UTC), every aircraft over the lower 48, with routes the aircraft sent over ACARS in place
of SWIM's (`tools/replay_history.py`). About 145 aircraft were followed on routes. Error in NM, median / 90th percentile:

| Seconds after the fix | Straight line | On the route, before easing and procedures | On the route now |
|---|---|---|---|
| 15 | 0.01 / 0.02 | 0.02 / 0.39 | 0.01 / 0.02 |
| 60 | 0.04 / 0.28 | 0.10 / 1.54 | 0.05 / 0.27 |
| 300 | 0.59 / 7.33 | 1.27 / 7.22 | 1.00 / 5.48 |
| 600 | 3.07 / 22.7 | 3.28 / 13.9 | 2.83 / 12.6 |
| 900 | 7.08 / 40.5 | 5.00 / 19.2 | 4.45 / 18.0 |

Radar fixes and SWIM's own routes weren't part of this test.

Measured with 7,000 made-up aircraft, 4,500 of them on routes: 0.18 s to write, against 0.07 s for `feed.npz`; 2 ms to put together an
answer for 250 NM, against 25 ms for `/v2/point?path=1`; and 7 ms for the client to place all 7,000.

## Status page

`feed_server.py` serves a status page at `/status` (`https://msclo.arkturis.com/status`), and the same figures as JSON at `/v2/status`. It reloads every minute.

- **Forecaster**, from `status.json`, which `adsb_forecaster.py` writes every minute (`--status`): aircraft
  tracked now, split by whether their newest fix is ADS-B or radar; a chart of the same every 5 minutes
  over the last 24 hours; aircraft served; adsb.lol queries per hour over the last 24 hours, with failures,
  today's count against the quota and the current query spacing; and the error model: forecast error at
  1, 5, 10 and 15 minutes per flight phase, the route-following comparison, and radar error with its
  equivalent ADS-B age. The 24-hour logs are saved with the forecaster's state, so they survive restarts.
- **MSCLO**, from the products `feed_server.py` builds: airport reports, satellite cloud layers, radar,
  3D clouds and their loop, surface maps, winds aloft, water vapor and object storage uploads. For each: status (OK,
  behind, failing, idle when it's only built while someone is watching), data time and age, builds in the
  last 24 hours (counted from when `feed_server.py` started), size and notes.

- **Requests**: a plain count of requests to `feed_server.py` per type, per hour, for the last 24 hours, with
  a chart of traffic against MSCLO requests. Types: point, circle (`/v2/lat/.../dist`), box, all, hex, callsign
  and registration for traffic; airport clouds, 3D clouds (whole country or near a point), the loop index and
  pictures, radar (whole country or near a point) and maps for MSCLO; health, the status page and unknown
  addresses. Only the type and the hour are kept, in `requests.json` beside `status.json`, so the counts
  survive restarts. `/health` includes the 24-hour totals. Viewers that read MSCLO pictures from object
  storage don't reach this server, so those reads aren't counted.

The page is plain HTML and SVG with its stylesheet at `/status.css`, because MSCLO's Content-Security-Policy
allows no inline styles or scripts. It shows nothing about any user. The nginx location blocks in `deploy/`
pass `/status` through to `feed_server.py`.

## Privacy

Request coordinates are rounded to 0.1° and nothing writes an access log, so no user location finer than
0.1° is stored. `demand.json` holds only circle names and times. LADD aircraft are kept apart and left out of every public output ([below](#ladd-aircraft)).
Cloud reports and radar are downloaded for the whole country at once, so the weather service can't tell where anyone is looking.

### Who an aircraft is

Nothing that's published has a registration, an ICAO address, an owner or a private aircraft's call sign in it, so MSCLO can't be used to look
up an aircraft or build a history of one. `anon.py` has the rules:

- **`id`** is a hash (BLAKE2b, 16 hex digits) of the internal identifier and a random 256-bit salt. A new salt is made at 4 am Eastern every day and
  overwrites the old one, so ids from two days can't be matched and an old one can't be traced back. `hex` holds the same value, because
  clients written for adsb.lol's format skip aircraft without it.
- The salt is in `id_salt.json`, readable by the forecaster's user only, so ids survive a restart. **Never publish it or back it up:** with it, ids
  can be traced by trying every aircraft. Delete it and restart to change the ids at once.
- **`flight`** is only given when it's airline-style (`DAL1482`), and never for LADD aircraft. **`squawk`** is only given for 7500, 7600 and 7700.
- **`t`** and `desc`, the type, are always given.
- `/v2/callsign/` finds only call signs that are published, and `/v2/reg/` answers 410.
- `feed_server.py` won't serve a `feed.npz` or `layers.npz` written by an older forecaster, so restart `adsb-forecaster` first when updating.

What this doesn't stop: following an aircraft on the map while it flies, including through 4 am, since its position is continuous; following one id through
the day; and matching a position against another tracker that does name aircraft. A rare type can also give an aircraft away.

`positions.json` and `aircraft_info.json` do name aircraft. They're the forecaster's own working files, and aren't served.

## LADD aircraft

Aircraft on the FAA's LADD list (do not display) are dropped from the FAA data as it arrives, before anything about them is
forecast or saved. Everything from SWIM goes through one function, `FlightPlanStore.upsert`, which asks `ladd.LaddGate` first.
A flight is dropped when its call sign, registration or ICAO address is on the FAA's list (which can hold call signs as well as
registrations) or has a LADD flag in the community aircraft database or adsb.lol's data. Some FAA messages have only a call sign,
such as `EJA123`: those are dropped once ADS-B, or another FAA message, has shown a listed aircraft using it. Until then nothing in
them says whose they are. An aircraft that isn't listed but uses such a call sign gets no FAA data either: it may be the listed one
under another address.

It fails closed. All FAA data is dropped unread, and forecasts stop, while the list is more than 45 days old, has fewer than 1,000
registrations (cut short, or a sign-in page saved by mistake), or has gone missing. Before the list has been installed for the first
time, the community flags are used on their own; put `LADD_REQUIRED=1` in `/etc/adsb-forecaster.env` to keep FAA data off until then.
The age is the file's modification time.

### Two sides

| | Has | Aircraft |
|---|---|---|
| `Forecaster` | FAA data and ADS-B. An ADS-B fix replaces a radar one, then follows the FAA route | Everything not on the LADD list |
| `AdsbOnly` | ADS-B only: adsb.lol's records and the community aircraft database | Only aircraft on the LADD list |

Each adsb.lol answer is split between them as it arrives, so an aircraft is only ever on one side. `AdsbOnly` has its own tracks,
aircraft details and error model, in memory only, and no way in for flight plans, routes, radar positions or anything learned from
them. A test flies the same aircraft with FAA data and without, and checks that everything `AdsbOnly` knows and would publish is
identical. The two sides meet in `Forecaster.feed_data`, when the feed is written. What they share: the LADD list decides which side
an aircraft is on, and one adsb.lol request serves both sides (there's one quota), so its timing depends on all traffic.

**Listed aircraft aren't published.** `SHOW_LISTED_AIRCRAFT=1` in `/etc/adsb-forecaster.env` would add them to the public feed, from
the ADS-B side alone, with an anonymous id and no call sign ([above](#who-an-aircraft-is)). Leave it off unless the FAA has confirmed that's allowed. They'd be shown where they were last seen, for up to 2
minutes, like every aircraft without an FAA route. Straight-line forecasts from ADS-B alone are less accurate: 10.6 NM off
on average (RMS) against 6.1 NM along the route at altitude, and 16.2 against 7.6 NM near airports (live, December 2026,
fixes at least a minute old).

`python3 ladd.py` shows the figures and the log:

- `ladd_log.jsonl` has a line an hour with how many FAA flight messages were checked and dropped, which list was in use (its
  checksum and date). It names no aircraft. "Late" is how many aircraft had FAA data before anything showed they are listed (a
  call-sign-only message, above): what they had is removed at once, before the next feed is written. "Found" is how many an hourly
  search still found on the FAA side after that, which should always be 0.
- `ladd_stats.json` has the number of different listed aircraft dropped in the last 24 hours. Repeats are spotted with 24 hourly Bloom
  filters, kept only in memory, each with its own random key and random noise in it, and thrown away after 24 hours. So nothing can say
  which aircraft they were, and the count starts over after a restart.
  It also has the history of how many listed aircraft were on ADS-B at one time: the average and the most, by hour, for 400 days.
  Hours when no one was watching, so nothing was asked of adsb.lol, are left out.

## Data terms

adsb.lol data is ODbL (share-alike, attribution). ADSBItalia data is CC BY-NC-SA 4.0 (attribution, non-commercial, share-alike).
ADSBItalia approved this project knowing that its map and API are public. FAA SWIM data may be redistributed in derived form but not
described as FAA data, isn't for operational (NAS-impacting) use, and requires honouring the LADD list.

## Query circles

adsb.lol answers one 250 NM circle per query. 21 circles cover the lower 48, the Florida Keys and the
Channel Islands (no point more than 248.3 NM from a centre), placed so that no circle's edge crosses any
hub's 40 NM terminal area: each terminal area is wholly inside a circle or wholly outside it, so one query
refreshes a hub's whole terminal area, and several hubs share one query (New York, Philadelphia and
Washington; Los Angeles, Las Vegas and Phoenix; Orlando and South Florida; Chicago and Detroit). Without
that rule 19 circles would be enough; no layout of 19 or 20 meeting it was found.

![Query circles](docs/query-circles.png)

## Demand

Every traffic request counts as demand for adsb.lol data, the same whoever sends it: SkyTag, the
Airspace 3D viewer or anyone else. A request with a location counts toward the circle it falls in;
`/v2/all` and the hex, callsign and registration lookups have no location, so each one's count is
spread evenly over all 21 circles. The forecaster polls whenever anyone has asked for traffic in the
last 15 minutes (with the box query it polls the whole country; with circles, the ones asked about).

## What gets published

Forecasts come only from FAA data. An aircraft following its FAA (SWIM) flight-plan route is
published with a forecast position and path along that route (`"type": "forecast"`). Every other
aircraft is published where it was last actually seen (`"type": "observed"`, with `seen_pos` giving
the age of that report) for up to 2 minutes, then dropped until it is seen again. Nothing is
dead-reckoned in a straight line. The forecaster still dead-reckons internally to choose its queries
and learn error rates, but those estimates are never published.

Aircraft with an FAA flight plan also carry `dep` and `arr`, the departure and arrival airports as filed
(`KLGA`, `LGA`, `1N7`). They come from the flight the FAA is tracking, not just the latest plan for the
callsign, because the plan for its next leg often arrives while it is still flying this one. LADD aircraft
are left out of the feed entirely, so their airports are never published.

Forecasts are estimates, not for navigation.

## Manifesto

I build every project by the principles in my personal manifesto on privacy, freedom, transparency and authenticity. The forecaster keeps no history: each new set of forecasts overwrites the last. Read the full text at [bradploeger.com/manifesto](https://bradploeger.com/manifesto/).
