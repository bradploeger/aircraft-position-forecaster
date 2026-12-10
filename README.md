# Aircraft position forecaster

Forecasts aircraft positions over the lower 48 up to 30 minutes ahead, from adsb.lol ADS-B data and,
optionally, FAA SWIM flight data. Feeds [Airspace 3D](https://bradploeger.github.io/tools/airspace/) and SkyTag
through `https://ads-b.arkturis.com`.

| File | What it does |
|---|---|
| `adsb_forecaster.py` | Polls adsb.lol 250 NM circles (self-tuning rate), tracks every aircraft, forecasts paths, detects landings, filters LADD aircraft, writes `feed.json` every 5 s |
| `swim_ingest.py` | FAA SWIM (SCDS) ingest: SFDPS and TFMS flight plans, routes, assigned altitudes and radar positions; NASR fix/airway lookup; IndustryLADD list |
| `feed_server.py` | HTTP API over `feed.json`, in the adsb.lol v2 format (`/v2/point/...`, `/v2/box/...`, `/v2/all`, `/v2/hex/...`, `/health`; `?path=1`, `?lead=`) |
| `deploy/` | systemd units and the nginx location block |

## Setup

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt
cp swim_config.example.json swim_config.json   # add your SCDS credentials; never commit this file
chmod 600 swim_config.json
```

Data the repo doesn't include (it's large or updated monthly):

- **`nasr/`**: the FAA 28-day NASR subscription, CSV edition, unzipped. Used for route expansion and runway
  ends (landing detection). Replace every 28 days.
- **`industry_ladd.txt`**: the FAA IndustryLADD list. Update within five business days of each monthly release.
- **`aircraft_db.sqlite`** is downloaded automatically (tar1090-db) and refreshed weekly.

Run with `python3 adsb_forecaster.py` and `python3 feed_server.py --feed feed.json --port 8090`
(each has `--help`). Set `ADSBLOL_API_KEY` if adsb.lol requires a key.

## Privacy

Request coordinates are rounded to 0.1° and nothing writes an access log, so no user location finer than
0.1° is stored. LADD aircraft are removed from every public output.

## Data terms

adsb.lol data is ODbL (share-alike, attribution). FAA SWIM data may be redistributed in derived form but not
described as FAA data, isn't for operational (NAS-impacting) use, and requires honouring the LADD list.
Forecasts are estimates, not for navigation.
