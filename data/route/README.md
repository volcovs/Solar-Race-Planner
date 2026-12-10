# Route files the deployed services load

Committed so the Docker image carries the route: the forecast refresh (`ingest.forecast_refresh`)
loads `segments.parquet` into the database when it has no route, and fetches the forecast at
`forecast_points.parquet`. Everything else under `data/` is built locally and not committed.

- `segments.parquet`: the route in 100 m segments (DAT-02), from `python -m solar_race_planner.ingest.segments`.
- `forecast_points.parquet`: where the forecast is fetched (WX-02), from
  `python -m solar_race_planner.ingest.forecast_points`.

Rebuild both after the route changes and commit them together.

Route data © OpenStreetMap contributors, available under the Open Database License (ODbL):
https://www.openstreetmap.org/copyright
