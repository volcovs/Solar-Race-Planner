# Route files the deployed services load

Committed so the Docker image carries the route: the forecast refresh (`ingest.forecast_refresh`)
loads `segments.parquet` into the database when it has no route, and fetches the forecast at
`forecast_points.parquet`. Everything else under `data/` is built locally and not committed.

- `segments.parquet`: the route in 100 m segments with speed limits, towns, elevation and grade,
  and roadside roughness (v4 in `docs/data-contracts.md`).
- `forecast_points.parquet`: where the forecast is fetched.

Rebuild them in this order after the route changes, and commit them together (elevation and
roughness use Google Earth Engine and need a key; see `ingest/gee.py`):

```bash
python -m solar_race_planner.ingest.segments          # segments, control stops, speed limits, towns
python -m solar_race_planner.ingest.elevation         # elevation_m, grade_pct (Copernicus GLO-30)
python -m solar_race_planner.ingest.roughness         # z0_m (ESA WorldCover)
python -m solar_race_planner.ingest.forecast_points
```

Route data © OpenStreetMap contributors, available under the Open Database License (ODbL):
https://www.openstreetmap.org/copyright
