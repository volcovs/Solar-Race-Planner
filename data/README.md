# data/

Local cache for pipeline outputs: route, forecasts, plans, back-tests.
Everything here except this file is git-ignored. Build it with the pipeline commands
in `docs/development.md`; formats are in `docs/data-contracts.md`.

```
data/
  route/route.parquet          race route (DAT-01)
  route/segments.parquet       the route in 100 m segments (DAT-02), with speed limits (DAT-06)
  route/control_stops.parquet  control stops on the route (DAT-03)
  route/raw/overpass.json      cached OpenStreetMap download (roads)
  route/raw/places.json        cached OpenStreetMap download (towns along the route)
  forecasts/live/              the live forecast (WX-07): one file per refresh and latest.json, the last good one
  forecasts/historical/        forecasts as issued for the reference race (WX-05): evening_before/, morning_of/
  stations/stations.parquet    BoM solar stations along the route (DAT-10)
  stations/solar.parquet       their daily solar exposure for the reference race window
  stations/raw/                BoM station list (cached) and the daily .zip files saved by hand
  plans/                       (later tickets)
```

`frontend/public/sample/route.geojson` is a small, simplified copy of the route for the
web app until the API serves it. Rebuild it with:

```bash
python -m solar_race_planner.ingest.route --geojson frontend/public/sample/route.geojson
```
