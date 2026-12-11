# Data contracts

Freeze these by the end of week 1. Changing a column after that needs a version
bump and a note in the team channel.

All tables are stored in PostGIS / (Geo)Parquet, rasters are COGs. Times are UTC. Distances are km
from the start line (Darwin).

## API endpoints at a glance

Interactive docs are at `http://localhost:8000/docs`. The request and response shapes are in the
`API:` sections below.

**Web app endpoints** (root):

| Method and path | What | Used by |
|---|---|---|
| `GET /health` | Status and version | Status pill, deploy smoke test |
| `GET /route` | Route as GeoJSON: simplified line, start, control stops, finish, and one feature per km with its road attributes | Overview, Map, Re-plan |
| `GET /route/segments?start_km=&end_km=` | Every 100 m segment in a window (at most 200 km) | Map detail |
| `GET /plan?plan_id=` | Current race's latest plan (or a past race's, by id): per-km time, speed and SoC on P10/P50/P90, stops, race days | Overview, Plan, Map, Re-plan |
| `GET /plans` | One plan per race start, latest first; `archived` marks past races | Race picker |
| `GET /forecast?plan_id=` | The forecast the plan was made on, at its km and planned times: irradiance, headwind | Map, offline banner |
| `GET /forecast/status` | When the newest forecast was issued and how old it is | Stale-forecast banner |
| `GET /layers/{landcover\|z0}` | Map layer: tile URLs, legend, credit | Map |
| `POST /plan/run` | Start a plan job; returns `202` and `status_url` | Scripts, operators |
| `GET /jobs/{id}` | Job status (`queued`, `running`, `completed`, `failed`) and result | Polling |
| `POST /replan` | Plan from the car's km, time and SoC to the finish, with the Car page's car | Re-plan |
| `POST /scenarios` | One to three what-if variants (start SoC, cloud timing, forecast band, drag, strategy) side by side | What-if |
| `POST /assistant` | The plan explainer: answers a question about the latest plan | Chat panel |

**Raw data and files** (`/api/v1`):

| Method and path | What |
|---|---|
| `GET /api/v1/route?start_km=&end_km=` | Route segments as rows, with provenance |
| `GET /api/v1/forecast?km=&valid_time=` | Stored forecasts; the nearest one to a km and time |
| `GET /api/v1/plan/latest`, `GET /api/v1/plan/{id}` | Stored plans with their segments |
| `GET /api/v1/plan/{id\|latest}/export.csv`, `.../export.pdf` | A plan day by day in local race time, as CSV or a printable PDF |
| `POST /api/v1/telemetry` | Live telemetry (needs `Authorization: Bearer <TELEMETRY_TOKEN>`) |
| `GET /api/v1/telemetry/latest` | Newest telemetry reading |

---

# Part 1: GeoParquet & Raw Data Files

## `data/route/route.parquet` (v1)

The race route as one line, built from OpenStreetMap by
`python -m solar_race_planner.ingest.route` (DAT-01). GeoParquet, EPSG:4326, one row.

| Column | Type | Meaning |
|---|---|---|
| `name` | string | Race config name, e.g. `bwsc-2025-route` |
| `length_km` | float | Geodesic length (WGS84 ellipsoid) |
| `osm_timestamp` | string (ISO 8601, UTC) | When the OSM data was last updated on the Overpass server |
| `built_at` | string (ISO 8601, UTC) | When this file was written |
| `attribution` | string | `© OpenStreetMap contributors, ODbL`; show wherever the route is shown |
| `geometry` | LineString | (lon, lat) in driving order, start line to finish |

`data/route/raw/overpass.json` caches the Overpass response with its query; delete it
or pass `--refresh` to download again.

## `data/route/segments.parquet` (v4)

The route cut every 100 m from the start line, built from `route.parquet` by
`python -m solar_race_planner.ingest.segments` (DAT-02). Parquet, one row per segment in
driving order (~30,000 rows). Distances are geodesic (WGS84), like `length_km`: segments are
contiguous, and the last `km_end` is the route's `length_km`.

| Column | Type | Unit | Meaning |
|---|---|---|---|
| `segment_id` | int32 | | Index from the start line: segment `n` starts at `n × 0.1` km, so the id stays the same between runs |
| `km_start` | float64 | km | Where the segment starts; equals the previous segment's `km_end` |
| `km_end` | float64 | km | Where it ends; 0.1 km after `km_start`, except the last segment, which may be shorter |
| `lat` | float64 | degrees, EPSG:4326 | Midpoint latitude |
| `lon` | float64 | degrees, EPSG:4326 | Midpoint longitude |
| `heading_deg` | float64 | degrees, 0–360 | Compass bearing of travel from the segment's start to its end (0 = north, 90 = east); the direction the car drives, which wind angles (MOD-03) use |
| `control_stop` | bool | | The segment holds a control stop (DAT-03) |
| `control_stop_name` | string, null | | That stop's name; null elsewhere |
| `speed_limit_kmh` | float64 | km/h | Legal limit (DAT-06): the lowest on any part of the segment. The car's own top speed is applied in the model, not here |
| `speed_limit_source` | string | | `osm`: an OpenStreetMap `maxspeed` tag. `default`: the road has none, so the region's default from the race config (`speed_limits.regions`): `urban_kmh` in a town (an OSM place, as for `in_town`) or on a residential street, `open_road_kmh` elsewhere. `race_config`: a `speed_limits.overrides` entry (a limit the race rules set) |
| `in_town` | bool | | A limit at or below the race config's `town.max_kmh`, and inside the outline of a city, town or village in OpenStreetMap; for a place drawn only as a point, within its type's radius (`town.radius_m`) |
| `town_name` | string, null | | That place's name; null elsewhere |
| `z0_m` | float64 | m | Log-averaged aerodynamic roughness length over the ±50 m roadside corridor (excluding ±10 m road centreline) from ESA WorldCover 10 m v200 (DAT-05, `python -m solar_race_planner.ingest.roughness`), mapped to `roughness_z0` in `route_segments` |
| `dominant_class` | int32, null | | Dominant ESA WorldCover v200 class code in the sampled corridor (`10`–`100`), or null where interpolated |

v2 added `control_stop` and `control_stop_name`; v3 added `speed_limit_kmh`, `speed_limit_source`,
`in_town` and `town_name`; v4 added `z0_m` and `dominant_class` (DAT-05, with provenance sidecar
`data/route/segments_roughness.meta.json`). The command refuses a route line that doesn't
begin at the race start, since its headings would point backwards.

## `data/route/control_stops.parquet` (v1)

The race's control stops placed on the route, written with `segments.parquet` (DAT-03). One row
per stop, in race order. Official km (race notes) and route km (OpenStreetMap) differ by a few km;
**the model uses `route_km`**. Stop duration, the driving window and the charging windows are in
the race config (`configs/race.*.yaml`), not here.

| Column | Type | Unit | Meaning |
|---|---|---|---|
| `stop_id` | int32 | | 1 for the first stop, in race order |
| `name` | string | | As in the race config |
| `official_km` | float64 | km | From the race notes |
| `route_km` | float64 | km | Where the stop is on our route |
| `lat` | float64 | degrees, EPSG:4326 | The stop's point on the route |
| `lon` | float64 | degrees, EPSG:4326 | |
| `off_route_m` | float64, null | m | How far the config's coordinates are from the route; null when interpolated |
| `km_source` | string | | `snapped`: the config gives coordinates, snapped to the nearest point on the route (of two near-equal passes, the one nearer the official km). `interpolated`: no coordinates (a stop on the highway), so the official km corrected by the stops around it |
| `segment_id` | int32 | | The segment it is on |

## `data/route/forecast_points.parquet` (v1)

Where the weather is sampled along the route, built from `route.parquet`, `segments.parquet` and
`control_stops.parquet` by `python -m solar_race_planner.ingest.forecast_points` (SCRUM-29). GeoParquet,
EPSG:4326, one row per point in route order (~230 rows). Feed the forecast client with
`RoutePoint(point_id, lat, lon)`; `forecast.parquet` rows join on `point_id`.

| Column | Type | Unit | Meaning |
|---|---|---|---|
| `point_id` | string | | `km_` + route km to 0.1 km, zero-padded (`km_0015.3`); sorts in route order. Derived from `km`, so it can shift if the route is rebuilt |
| `km` | float64 | km | Where the point is on our route |
| `kind` | string | | `start`, `finish`, `control_stop`, `hazard`, `town` or `regular` |
| `name` | string, null | | The place's name; null for `regular` |
| `official_km` | float64, null | km | Race-notes km (start, finish, control stops, hazards); null otherwise |
| `lat` | float64 | degrees, EPSG:4326 | The point on the route |
| `lon` | float64 | degrees, EPSG:4326 | |
| `first_segment_id` | int32 | | First segment the point serves |
| `last_segment_id` | int32 | | Last one; segments `first..last` are consecutive |
| `n_segments` | int32 | | How many it serves |
| `geometry` | Point | | (lon, lat) |

**Notes:**
- Start, finish and control stops are always points. No gap between points exceeds `spacing_km`
  (config, 10-20, default 15); regular points split a longer gap evenly.
- Hazards (wind spots) and towns are added from the config unless within `min_gap_km` of a start,
  finish, control stop or (for towns) hazard; the command lists those it skips.
- Each segment is served by the point nearest its midpoint, so every segment belongs to exactly one point.


## `data/stations/stations.parquet` (v1)

Bureau of Meteorology (BoM) stations with daily global solar exposure along the route, built by
`python -m solar_race_planner.ingest.stations` (DAT-10). One row per station, in route order: the
stations pinned in the race config (`stations.ids`), each within `stations.max_off_route_km` of the
route. Without `ids`, the command suggests at most one per `stations.spacing_km` of route, the one
nearest the road, whose record covers the reference race window (`reference_race`).

| Column | Type | Unit | Meaning |
|---|---|---|---|
| `station_id` | int32 | | BoM station number (Climate Data Online pads it to 6 digits) |
| `name` | string | | As in BoM's station list |
| `lat`, `lon` | float64 | degrees, EPSG:4326 | The station |
| `route_km` | float64 | km | Route km of the nearest point on the route (to ~50 m) |
| `off_route_km` | float64 | km | Geodesic distance from that point |

## `data/stations/solar.parquet` (v1)

Daily global solar exposure at those stations for the reference race window, read from the
Climate Data Online files (product IDCJAC0016) saved by hand in `data/stations/raw/`, as .zip files
or unpacked folders (BoM blocks
automated downloads; the command lists the stations still missing). One row per
`(station_id, date)` with a value; days without one are left out.

| Column | Type | Unit | Meaning |
|---|---|---|---|
| `station_id` | int32 | | As in `stations.parquet` |
| `date` | date | local day | The day the total covers, midnight to midnight local time (not UTC) |
| `exposure_mj_m2` | float64 | MJ/m² | Total global solar exposure on a horizontal surface that day |
| `source` | string | | `bom_satellite_daily` |

**Notes:**
- **Satellite, not a ground instrument:** BoM derives this value from satellite images; the
  station only gives the place. It is an independent check on the forecast, not a measurement
  at the site.
- **Daily totals only:** MJ/m² per day is not irradiance (W/m²). Compare it with the forecast's
  irradiance summed over the same local day (1 MJ/m² = 1e6 J/m²; W/m² × seconds = J/m²), never
  hour by hour.
- **Terms:** acknowledge "© Commonwealth of Australia, Bureau of Meteorology". BoM's terms forbid
  reproducing, modifying or supplying the data without written permission, so the files stay in
  `data/` (git-ignored); see `docs/bwsc-facts.md`.

## API: `GET /route`, `GET /route/segments`

The map's route (SCRUM-39), served from `route_segments`. GeoJSON (`application/geo+json`),
coordinates `[lon, lat]` in EPSG:4326, rounded to 5 decimals. 404 while the database has no route.

`/route`: a FeatureCollection with an `attribution` and `bin_km` (1). Features, by `properties.kind`:

| `kind` | Geometry | Properties |
|---|---|---|
| `route` | LineString | `length_km`. The whole route through segment midpoints, simplified (Douglas-Peucker, ~50 m) |
| `start`, `control_stop`, `finish` | Point | `name`, `km` (route km) |
| `segment` | LineString | One per km, in order: `km_start`, `km_end`, mean `elevation_m` and `slope_pct`, `heading_deg` (circular mean), `speed_limit_kmh` (the lowest in the km), `roughness_z0` (the highest), `control_stop_name` (null without one). Each starts where the previous one ends |

The `route` and stop features are the shape of `public/sample/route.geojson` (`RouteFile` in
`frontend/src/lib/route.ts`).

`/route/segments?start_km=&end_km=`: every 100 m segment in that window (at most 200 km; 422
otherwise), as Point features with all `route_segments` columns. For detail where the map needs it.

## API: `GET /plan` and `GET /forecast`

What the race timeline (FE-03) and the map read; served since SCRUM-39, and what the web app
calls by default (SCRUM-88). `VITE_API_MOCK=true` answers them in the browser from
`frontend/src/mocks/` instead. The TypeScript types are in `frontend/src/lib/plan.ts`.

Both show the current race: the newest plan whose race started at most 10 days ago (or starts later).
A past race's plan (`ingest.archived_forecast`, listed by `GET /plans` with `archived: true`) is shown
only when asked for with `plan_id`; `POST /replan`, `POST /scenarios` and `POST /assistant` take the same
`plan_id`. `/forecast` samples the forecast issue the plan was made on (the newest issued before the plan
was made and before its race started), so a past race shows its own forecast, not today's.

Both answer 404 until there is a plan. `/plan` is what the plan job stored (`GET /jobs/{id}`
`result`), so it also carries that summary (`finish_eta`, `safe_under_p10`, `first_unsafe_km`,
`feasible`, `provenance`, ...); a plan that no job made is rebuilt from `plans` / `plan_segments` with
the reference car's `min_soc`. How the plan is made: see "Planner: from the database to a plan" below.

**Caching:** each response is built once per data version (latest plan, newest forecast issue,
route) and kept in memory; repeats are served gzipped with an `ETag` (`If-None-Match` gives 304)
and `Cache-Control: max-age=30`. A finished plan job clears the cache.

JSON with one array per quantity ("columns"), all the same length and ordered by km. Times
are ISO 8601 UTC strings.

`/plan`: the latest plan.

| Field | Type | Meaning |
|---|---|---|
| `plan_id`, `created_at` | string | Which plan, and when it was made |
| `timezone` | string | IANA zone of the race (e.g. `Australia/Darwin`), for local clock times |
| `min_soc` | number | The car's battery floor (0–1), from its profile; the UI warns where `soc_p10` falls below it |
| `stops` | `{kind, name, km}[]` | The start, control stops and finish the plan was made for, in race order (`kind`: `start`, `control_stop` or `finish`) |
| `days` | `{day, start_km, end_km}[]` | Where each race day starts and ends |
| `km` | number[] | Samples along the route, finer than 1 km |
| `time_utc` | string[] | Planned time at each km |
| `speed_kmh` | number[] | Target speed |
| `soc`, `soc_p10`, `soc_p90` | number[] | Planned battery state of charge (0–1) and its P10/P90 band |

`/forecast`: the weather along the route at the planned arrival times (WX-06).

| Field | Type | Meaning |
|---|---|---|
| `model`, `issue_time_utc` | string | Which forecast: its `source` and the newest `issued_at`. Only that issue is used |
| `plan_id` | string | The plan whose times it is sampled at |
| `km`, `time_utc` | number[], string[] | Samples along the route: the plan's own km and planned times |
| `ghi_w_m2` | number[] | Global horizontal irradiance (P50), W/m² |
| `headwind_ms` | number[] | Wind along the route, m/s: + against the car, − behind it |
| `clear_sky_share` | number | Share of samples the issue doesn't reach (>50 km or >3 h away), which are clear sky and calm. The planner (MOD-10) fills only the times the forecast has none for (before its first or after its last) with the clear sky |

## API: `POST /replan` (draft)

The re-plan screen (FE-06) sends where the car is now; BE-05 answers with a new plan from
there to the finish, in the `/plan` shape above. Its first stop is the re-plan point (`kind`
`start`), followed by the stops still ahead. Mocked like the others until BE-05 exists.

| Field | Type | Meaning |
|---|---|---|
| `km` | number | The car's position, km from the start line |
| `time_utc` | string | When it was there, ISO 8601 UTC (the page asks for local race time and converts) |
| `soc` | number | Battery state of charge then, 0–1 |
| `car` | object | The car profile, as in `configs/car.reference.yaml` (see below) |

## `data/forecasts/forecast_<issue_time>.parquet` (v2)

Multi-model, multi-point weather forecast sampled along the route from the Open-Meteo Forecast API, with
the ensemble P10/P50/P90 next to the deterministic values. Parquet, one row per
`(point_id, time_utc, model)`. Produced by `OpenMeteoClient.fetch_forecast_with_quantiles`, which returns
this table as a DataFrame (`fetch_forecast` returns it without the last 13 columns, the ensemble block);
`forecast_contract.write_forecast` (WX-08) saves it as one file per forecast issue,
`forecast_<issue_time>.parquet`, e.g. `forecast_20250824T000000Z.parquet` (the oldest `issue_time_utc` in
it). Called `forecast.parquet` elsewhere in this document.

**Checking a file:** `python -m solar_race_planner.ingest.forecast_contract validate <files>` exits
non-zero on any schema error (CI runs it on a generated sample). `SCHEMAS` in
`ingest/forecast_contract.py` is this table as code; change both together.

v2 added `model_run_utc` and switched the client from a single `model` string to `models`
(default: `ecmwf_ifs`, `gfs_seamless`, `icon_seamless`, `ukmo_seamless`). v3 added `ensemble_model`,
`ensemble_issue_time_utc` and the ensemble quantile columns (`n_members_*`, `ghi_p*`, `wind_speed_p*`,
`headwind_p*`); all v2 columns and rows are unchanged.

| Column | Type | Meaning |
|---|---|---|
| `point_id` | string | Identifier of the route sample point, as given by the caller (`str(RoutePoint.point_id)`) |
| `time_utc` | timestamp (UTC, unit `s`) | Valid time of the forecast step |
| `step_minutes` | int | Step / averaging length in minutes (`15` or `60`) |
| `shortwave_radiation` | float | GHI, W/m² — **average over the preceding `step_minutes`**, not instantaneous |
| `direct_normal_irradiance` | float | DNI, W/m² — **average over the preceding `step_minutes`**, not instantaneous (`NaN` if unsupported by the model) |
| `diffuse_radiation` | float | DHI, W/m² — **average over the preceding `step_minutes`**, not instantaneous (`NaN` if unsupported by the model) |
| `wind_speed_10m` | float | Wind speed at 10 m, **m/s** (always requested with `wind_speed_unit=ms`) |
| `wind_direction_10m` | float | Wind direction at 10 m, degrees 0–360, direction the wind blows from |
| `wind_gusts_10m` | float | Wind gusts at 10 m, **m/s** |
| `temperature_2m` | float | Air temperature at 2 m, °C |
| `cloud_cover` | float | Total cloud cover, % (0–100) |
| `model` | string | Requested Open-Meteo model identifier (e.g. `ecmwf_ifs`, `gfs_seamless`, `icon_seamless`, `ukmo_seamless`) |
| `model_run_utc` | timestamp (UTC, unit `s`) | Model run initialization time from Open-Meteo's static `meta.json` (`NaT` if unavailable) |
| `issue_time_utc` | timestamp (UTC, unit `s`) | When this batch was **fetched** (cache time for cached batches) |
| `request_url` | string | Full Open-Meteo request URL used to produce the row |
| `ensemble_model` | string, null | v3. The ensemble the quantiles on this row come from; null when the row's model has none |
| `ensemble_issue_time_utc` | timestamp (UTC, unit `s`), null | v3. When that ensemble batch was **fetched** |
| `n_members_ghi` | Int32 (nullable) | v3. Ensemble members with a GHI value at this step (control run included) |
| `n_members_wind` | Int32 (nullable) | v3. Ensemble members with both a wind speed and a wind direction value at this step |
| `ghi_p10`, `ghi_p50`, `ghi_p90` | float | v3. Ensemble GHI quantiles, W/m²; **P10 is the pessimistic side** |
| `wind_speed_p10`, `wind_speed_p50`, `wind_speed_p90` | float | v3. Ensemble wind speed quantiles at 10 m, m/s |
| `headwind_p10`, `headwind_p50`, `headwind_p90` | float | v3. Ensemble wind along the route, m/s: + against the car, − behind it; **P90 is the pessimistic side** |

**Required and allowed values** (what the validator checks):

| Column | Required | Missing values | Allowed |
|---|---|---|---|
| `point_id`, `model`, `request_url` | yes | no | text |
| `time_utc`, `issue_time_utc` | yes | no | UTC timestamp |
| `model_run_utc` | yes (v2) | yes (`NaT`) | UTC timestamp |
| `step_minutes` | yes | no | `15` or `60` |
| `shortwave_radiation`, `direct_normal_irradiance`, `diffuse_radiation` | yes | yes (`NaN`) | 0–1500 W/m² |
| `wind_speed_10m` | yes | yes | 0–100 m/s |
| `wind_gusts_10m` | yes | yes | 0–150 m/s |
| `wind_direction_10m` | yes | yes | 0–360° |
| `temperature_2m` | yes | yes | −60–60 °C |
| `cloud_cover` | yes | yes | 0–100 % |
| Column | Required | Missing values | Allowed |
|---|---|---|---|
| `<weather variable>_p10`, `_p50`, `_p90` | no | yes | the variable's range; p10 ≤ p50 ≤ p90 |
| `ensemble_model` | no | yes | text |
| `ensemble_issue_time_utc` | no | yes | UTC timestamp |
| `n_members_ghi`, `n_members_wind` | no | yes | whole numbers, 0–1000 |
| `ghi_p10`, `ghi_p50`, `ghi_p90` (WX-04) | no | yes | 0–1500 W/m²; p10 ≤ p50 ≤ p90 |
| `wind_speed_p10`, `wind_speed_p50`, `wind_speed_p90` (WX-04) | no | yes | 0–100 m/s; p10 ≤ p50 ≤ p90 |
| `headwind_p10`, `headwind_p50`, `headwind_p90` (WX-04) | no | yes | −100–100 m/s; p10 ≤ p50 ≤ p90 |
| `km` (historical files, WX-05) | no | no | 0–10,000 km |

Any other column is an error (a typo or an unannounced change). No two rows may share
`(point_id, time_utc, model)`, and a file must have rows.

**Versions:** the file's Parquet metadata names its contract (`solar_race_planner.contract` =
`forecast/3`); a file without it is checked as the current version. A change of columns needs a
version bump and a note to the team; the validator still accepts the previous versions (v2: no
ensemble block; v1: no `model_run_utc` either), so old readers keep working. The ensemble columns
are an error in a file that names v2 or v1.

**Notes:**
- **Model set & missing variables:** Default models are `ecmwf_ifs` (9 km HRES), `gfs_seamless`,
  `icon_seamless`, and `ukmo_seamless`. `bom_access_global` was retired on 2025-06-26 and raises
  `ValueError` if requested. Variables unsupported by a model (or beyond its forecast horizon) are stored as `NaN` — **never `0`** — and missing variables/models emit a `UserWarning`.
- **Irradiance averaging:** values are means over the **preceding** `step_minutes`
  (e.g. `01:00` with `step_minutes=60` is the mean of `00:00–01:00`). Downstream solar
  models (`pvlib`) must use `step_minutes` to apply the midpoint offset.
- **15-minute availability:** native 15-minute data exists only for Europe and North America.
  For Australia the 15-minute values are interpolated from the hourly forecast, so they add
  request weight without new information. The client defaults to `hourly`.
- **Caching & rate pacing:** raw JSON per batch is cached under `data/forecasts/raw/` (key:
  request URL hash), default TTL 30 min (`cache_ttl_seconds=1800`). Between non-cached HTTP
  batches, requests are paced to stay within `max_weight_per_minute` (default `500`).
- **Model forecasts, not observations:** all values are numerical weather prediction output, not measurements.
- **Ensemble block (v3):** each row gets the quantiles of the ensemble of its own model family
  (`ecmwf_ifs`/`ecmwf_ifs025` → `ecmwf_ifs025_ensemble`, `gfs_seamless` → `ncep_gefs_seamless`,
  `icon_seamless` → `dwd_icon_seamless_eps`). Models without an ensemble (`ukmo_seamless`), times the
  ensemble does not cover and every 15-minute row (`step_minutes = 15`: ensemble values are hourly means,
  so they are not attached to a 15-minute mean, even at the full hour) keep `NaN` in these columns,
  **never `0`**; `ensemble_model` is null on those rows. Source table and method:
  `forecast_quantiles.parquet` below.
- **Attribution (CC BY 4.0):** show "Weather data by Open-Meteo.com", with a link, wherever the data is shown.

## `data/forecasts/forecast_quantiles.parquet` (v1): the ensemble table behind it

Ensemble forecast reduced to P10/P50/P90, sampled at the same route points as `forecast.parquet`. Parquet,
one row per `(point_id, time_utc, model)`, where `model` is the ensemble. Produced by
`OpenMeteoClient.fetch_ensemble_quantiles`, which returns this table as a DataFrame; v3 above is this
table joined to the deterministic one. It keeps `request_url` and the ensemble's own names for traceability.

| Column | Type | Unit | Meaning |
|---|---|---|---|
| `point_id` | string | | As in `forecast_points.parquet` |
| `time_utc` | timestamp (UTC, unit `s`) | | Valid time, hourly |
| `step_minutes` | int | min | Always `60` (no 15-minute ensemble data) |
| `model` | string | | Ensemble requested from Open-Meteo: `ecmwf_ifs025_ensemble`, `ncep_gefs_seamless` (`dwd_icon_seamless_eps` optional) |
| `n_members_ghi` | int32 | | Members with a GHI value at this step (control run included) |
| `n_members_wind` | int32 | | Members with both a wind speed and a wind direction value at this step |
| `ghi_p10`, `ghi_p50`, `ghi_p90` | float64 | W/m² | GHI quantiles; **P10 is the pessimistic side** |
| `wind_speed_p10`, `wind_speed_p50`, `wind_speed_p90` | float64 | m/s | Wind speed at 10 m |
| `headwind_p10`, `headwind_p50`, `headwind_p90` | float64 | m/s | Wind along the route: + against the car, − behind it; **P90 is the pessimistic side** |
| `issue_time_utc` | timestamp (UTC, unit `s`) | | When this batch was **fetched** (cache time for cached batches) |
| `request_url` | string | | Full Open-Meteo request URL |

**Notes:**
- **Method:** linear interpolation (`numpy.nanquantile`) over the members of one ensemble at one step.
  Quantiles are NaN where fewer than `min_members` (default 10) members have a value. Quantiles of
  different ensembles are **not** combined; MOD-08 picks an ensemble (or a combination rule).
- **Headwind** is computed per member (`speed × cos(wind_from_direction − heading)`) and then reduced,
  so it cannot be rebuilt from the speed quantiles. `heading` is the circular mean of the segments'
  `heading_deg` a point serves (`point_headings`, from `forecast_points.parquet` and `segments.parquet`);
  without a heading the `headwind_*` columns are NaN. A point covers up to ~15 km, so on a bend this is
  an average direction. Wind direction itself gets no quantiles (it is circular).
- **Variables:** only `shortwave_radiation` (GHI), `wind_speed_10m` and `wind_direction_10m` are
  requested. Checked on a real run (5 route points, 2 days): both `ecmwf_ifs025_ensemble` (51 members)
  and `ncep_gefs_seamless` (31) return all three for every member, with no gaps. **Not requested, so
  not verified:** DNI and DHI (the ticket warns ensembles may lack some irradiance variables), gusts,
  temperature and cloud cover; `dwd_icon_seamless_eps` has not been run yet.
- **Missing data:** variables or ensembles an API response lacks are NaN, never `0`, and emit a
  `UserWarning`.
- **Averaging and resolution:** GHI is the mean over the preceding hour. Ensembles are coarser than the
  deterministic models (ECMWF IFS ensemble 0.25°, 3-hourly) and Open-Meteo converts them to hourly
  values, so part of each series is interpolated.
- **Hourly quantiles are not daily ones:** the P10 of each hour is not the P10 of the day's energy, and
  P10 GHI together with P90 headwind is more pessimistic than the P10 of the battery.
- **No history:** Open-Meteo keeps individual members for only a few days, so these quantiles cannot be
  rebuilt for the 2025 reference race (see `docs/test-plan.md`).
- **Weight:** about 12.2 "calls" per point and model for 3 variables and 7 days (measured: 1 point,
  3 models = 36.6). Requests are sized by `max_weight_per_minute`, not by `max_requests`.
- **Attribution (CC BY 4.0):** show "Weather data by Open-Meteo.com", with a link, wherever the data is shown.

## Weather per segment at arrival time (v1)

Not a file: what `SegmentWeather(forecast, points, segments, model=None).interpolate(segment_ids,
arrival_times)` returns (`solar_race_planner.ingest.interpolate`, WX-06), for the energy model and the
optimiser. Build `SegmentWeather` once from a forecast table (live `forecast.parquet` or the historical
files), `forecast_points.parquet` and `segments.parquet`; each call is a few NumPy operations
(~10 ms for the whole route). One row per `(segment_id, arrival time)` given, in that order.

| Column | Type | Meaning |
|---|---|---|
| `segment_id` | int | As given |
| `time_utc` | timestamp (UTC) | The arrival time (naive times are taken as UTC) |
| `km` | float64 | The segment's middle, where it is placed between forecast points |
| every forecast variable | float64 | Same names and units as `forecast.parquet` (`shortwave_radiation`, `temperature_2m`, `wind_direction_10m`, ..., and quantile columns if present) |
| `extrapolated` | bool | The arrival time lies before the forecast's first step or after its last, so the nearest step's value was held |

- **Time:** linear between steps. Irradiance (GHI, DNI, DHI) is a mean and `wind_gusts_10m` a maximum
  over the preceding step, so those values (and their quantiles) sit at the step's middle; the other
  variables sit on the step's time.
- **Space:** between the two forecast points either side of the segment's middle, inverse-distance
  weighted along the route (linear in km). Before the first or after the last point, that point's value.
- **Wind direction** is averaged as a direction (unit vectors): 350° and 10° give 0°.
- **Missing values:** a value missing at a neighbour (a variable the model does not give) stays NaN.
- **One model at a time:** pass `model` when the forecast holds several; it refuses to mix them.

## Speed plan (v1)

Not a file: what `optimise(car, segments, weather, rules, start_utc, start_soc)` returns
(`solar_race_planner.model.optimiser`, MOD-06), for the plan API (`GET /plan`, `POST /replan`). It is
the fastest plan from the first segment given to the finish with the SoC never below the car's
`battery.min_soc`; `segments` from where the car is (re-plan) or from the start, `weather` a
`SegmentWeather` (WX-06), `rules` the race rules (MOD-05) on the same km. Raises `ValueError` when no
speed keeps the SoC above the floor.

`Plan.segments`: one row per segment, in driving order.

| Column | Type | Unit | Meaning |
|---|---|---|---|
| `segment_id`, `km_start`, `km_end` | as in `segments.parquet` | | |
| `speed_kmh` | float64 | km/h | Target speed: the stage's speed capped by the segment's limit and the car's top speed |
| `arrival_utc` | timestamp (UTC) | | When the car reaches the segment's end, before any stop there; a segment driven after a night arrives the next day |
| `soc` | float64 | 0–1 | State of charge at the segment's end |

`Plan.stops`: every control stop and night, in order: `kind` (`control_stop` or `night`), `km`,
`start_utc`, `end_utc`, `soc_start`, `soc_end` (the array charges while the pack is unsealed).
Also `start_utc`, `finish_utc`, `total_time`, `final_soc` and `min_soc` (the lowest on the way).

- **Method:** dynamic programming over (stage, SoC bin). Stages of at most `stage_km` (15) end at every
  control stop, clock border and the finish; one speed per stage from `speeds_kmh` (50–110 km/h, every
  5); per SoC bin (`soc_step`, 0.5 %) only the earliest arrival is kept.
- **Approximations:** arriving later in more sun can be better, and such a state is lost when it shares
  a bin with an earlier one (smaller bins keep more, slower); sun and weather are read at the stage's
  middle segment, at the middle of the time on it, from a 10-minute grid; when the window closes the
  car finishes its 100 m segment and stops, and those seconds cost the rules' penalty.
- **Planning again with another floor:** `optimiser(...)` takes the same inputs and returns
  `floor -> Plan`. The route, rules and weather are laid out once (most of the time), so MOD-07's loop,
  which plans again with a margin, only searches again.

## Plan check and forecast loop (v1)

Not a file: what `plan_until_consistent(car, segments, weather, rules, start_utc, start_soc)` returns
(`solar_race_planner.model.forecast_loop`, MOD-07), a `LoopResult`: the last `plan` (a speed plan,
above), its `check`, the `log` and `settled`. It plans, re-interpolates the forecast at every
segment's own planned time (WX-06) and drives the plan's speeds and stops again segment by segment
(`check_plan`); when that takes the SoC below the floor, it plans again keeping the difference as a
margin above the floor, at most 4 times. `settled` is false when no plan passed (after 4, or when a
plan with the margin is impossible); its check then says where the SoC goes below the floor. Raises
`ValueError` only when not even the first plan is possible.

`check`: one row per segment, in driving order.

| Column | Type | Unit | Meaning |
|---|---|---|---|
| `segment_id`, `km_end` | as in the plan | | |
| `arrival_utc` | timestamp (UTC) | | The plan's ETA at the segment's end |
| `ghi_w_m2` | float64 | W/m² | Forecast GHI on the segment at the middle of the time on it: what `GET /forecast` shows |
| `headwind_ms` | float64 | m/s | Wind along the route at car height then: + against the car |
| `soc` | float64 | 0–1 | SoC at the segment's end in the check; can go below the floor, or below 0 (the energy missing) |
| `array_w` | float64 | W | Mean power from the array while driving the segment (MOD-10: `GET /plan`'s solar curve) |
| `motor_w` | float64 | W | Mean power the drivetrain takes from the battery bus while driving it (− where regen gives some back) |

`log`: one row per iteration, for the back-test to show the convergence: `iteration`,
`planning_floor` (the floor the plan was made with: the car's plus the margin), `finish_utc`,
`eta_change_min` (the most any segment's ETA moved since the previous plan, nights left out; NaN for
the first), `planned_min_soc` and `checked_min_soc` (the lowest SoC after a segment, in the plan and
in the check).

- **Why it checks instead of only re-planning:** the optimiser already reads the forecast at the
  arrival time of every way it tries, so planning again with the forecast at the new ETAs gives the
  same plan (ETAs change by 0 min). What it approximates is reading the weather at one segment and one
  time per stage; the check reads every segment at its own time, and the stops every 10 minutes.
- **No oscillation:** the margin only grows, so the loop cannot swing between two plans.

## Risk check: plan on P50, protect P10 (v1)

Not a file: what `check_risk(car, segments, weather, rules, plan, start_soc, weather_p10=..., weather_p90=...)`
returns (`solar_race_planner.model.risk`, MOD-08), a `RiskResult`. It drives the plan's speeds and stops
with MOD-07's `check_plan` on three days: the forecast's (`weather`, the median), a pessimistic one and
an optimistic one. About 1 s on the demo route.

`quantile_forecast(forecast, headings, side)` makes those days from `forecast.parquet` v3 (WX-04), in
the forecast's own columns, to give to `SegmentWeather` (WX-06) like the forecast itself (so the GHI
quantile is read as an hourly mean too):

| | `side="p10"` (pessimistic) | `side="p90"` (optimistic) |
|---|---|---|
| GHI (`shortwave_radiation`) | `ghi_p10`, never above the forecast's | `ghi_p90`, never below it |
| DNI, DHI | scaled with the GHI | scaled with the GHI; where the forecast has no sun, the P90's is all diffuse |
| Wind along the road | `headwind_p90`, never below the forecast's | `headwind_p10`, never above it |
| Wind across the road | the forecast's | the forecast's |

`headings` is the travel direction per `point_id` (`ingest.open_meteo_ensemble.point_headings`), the
direction the ensemble's headwind is measured along. Where the ensemble has no value (beyond its range,
a model without one) the forecast is kept: no spread there. Raises `ValueError` when the forecast has no
ensemble values at all, or a point has no heading.

`band`: one row per segment, in driving order.

| Column | Type | Unit | Meaning |
|---|---|---|---|
| `segment_id`, `km_end` | as in the plan | | |
| `soc` | float64 | 0–1 | SoC at the segment's end on the forecast's day (MOD-07's check) |
| `soc_p10` | float64 | 0–1 | The same on the pessimistic day; below 0 the battery would be flat (the energy missing) |
| `soc_p90` | float64 | 0–1 | The same on the optimistic day |

`safe_under_p10`: `soc_p10` stays at or above the car's `min_soc` everywhere. `first_unsafe_km`: the
`km_end` of the first segment where it does not (null when safe). The band and the flag are what
`GET /plan` shows as `soc_p10`, `soc_p90` and `safe_under_p10`; its 0–1 fields clip values below 0.

- **A conservative bound:** P10 sun and P90 headwind at every point and every hour at once is a worse
  day than any real one, which is cloudier than its median in some places and sunnier in others.
  "Unsafe" means no margin if the whole day goes badly, not a plan that will fail.
- **Never better than the plan:** each quantile is capped at the forecast, so the pessimistic day has
  no more sun and no less headwind than the forecast's, and the band holds the planned SoC.
- **The optional re-plan:** a plan that is safe under P10 is planned on the pessimistic day itself,
  `plan_until_consistent(car, segments, weather_p10, ...)` (MOD-07). A higher floor on the P50 plan
  does not get there on a whole race: the shortfall adds up day after day (on the demo route, 8 % less
  sun and 1 m/s more headwind come to more than the whole battery), and a plan that survives the P10 day
  is one the optimiser could pick on that day, so the one it picks there is at least as fast.

## Planner: from the database to a plan (v1)

Not a file: how `plan_race(data, inputs)` (`solar_race_planner.model.planner`, MOD-10) makes what
`POST /plan/run`, `POST /replan` and `POST /scenarios` answer (`provenance.model_name`
`dp_forecast_loop_v1`). `model/plan_bridge.py` turns the stored data into the MOD modules' inputs:

| MOD input | From |
|---|---|
| `segments` | `route_segments`: the route's km points from where the car is (`start_km`) to the finish, with a cut at each control stop and clock border ahead; each segment has the road of the point it starts after (heading, limit, grade, `z0_m` from `route_segments.roughness_z0`, averaged as logarithms) |
| `rules` | `race_rules_for`: MOD-05's `RaceRules.from_config` on the race config, with the route's own control stops and end |
| P50 weather | `weather_forecasts` as a WX-06 forecast table (`forecast_table`: the latest issue per km and time; the step is the most common gap; DNI and DHI only when given wherever there is sun, else the energy model splits the GHI) |
| P10 and P90 weather | MOD-08's `quantile_forecast` from `ghi_p10` / `ghi_p90`; when no row has a band (all three 0), 80 % and 110 % of the forecast's sun, said in `provenance.notes` |

Then: MOD-07's loop on the requested band (`weather`) with the speeds 40–110 km/h every 5, 25 km
stages and 1 % SoC bins (`PLAN_OPTIONS`); MOD-08's check on the plan's speeds and stops gives `soc`,
`soc_p10`, `soc_p90` (clipped to 0–1), `safe_under_p10` and `first_unsafe_km`; MOD-07's check on the
requested band gives `feasible` and the power curves (`array_w`, `motor_w`).

- **Strategies:** `planned` is the loop's plan; `constant` holds its average moving speed (`cruise_kmh`)
  everywhere the limits allow, through the same rules, whatever it does to the battery (so `feasible`
  can be false).
- **No speed keeps the floor:** the plan is the slowest speed (40 km/h), `feasible` false, and
  `provenance.notes` says so.
- **Where the forecast does not reach:** no rows at all, a clear sky (the backend's curve) at 80 %,
  95 % and 100 % for P10, P50 and P90, calm and 25 °C; the times before the first or after the last
  forecast time, the same clear sky, with the share of the route in `provenance.notes`.
- **`weather_shift_h`:** the car meets at time t the clouds forecast for t − shift, as their share of
  the clear sky then (at most 1.2), under the sun of t.
- **Race days:** each night on the way ends one; numbered by local date (Darwin) from the day the car
  sets off.
- **Time:** about 4–5 s for the whole race (most of it the optimiser; the loop usually checks twice,
  and lays the route out once for both). `POST /scenarios` runs up to three in a row.
- **Not yet:** `weather_forecasts` has no headwind quantiles, so the band from a stored forecast is the
  sun's only; `GET /forecast` still samples with the backend's own `Weather` (nearest point, clear sky
  beyond 50 km or 3 h).

## `data/evaluation/baselines.parquet` (v1)

Baseline array-power forecasts for the reference race, written by
`python -m solar_race_planner.evaluate.baselines` (AI-01) from `data/reference/telemetry.parquet`
(DAT-08), `data/route/segments.parquet` and, if present, `data/forecasts/historical/*.parquet`
(WX-05). One row per issue time (every 30 min on the telemetry clock) and lead time (30, 60, 180,
360 min), kept only where the telemetry has a measurement at the valid time. Each baseline uses only
what was known at the issue time; the car's position at the valid time comes from the telemetry.

| Column | Type | Unit | Meaning |
|---|---|---|---|
| `issue_time_utc` | timestamp (UTC) | | When the forecast is made |
| `lead_minutes` | int | min | How far ahead |
| `time_utc` | timestamp (UTC) | | Valid time: `issue_time_utc` + `lead_minutes` |
| `km` | float64 | km | Where the car was at the valid time |
| `observed_w` | float64 | W | Measured array power at the valid time |
| `include` | bool | | Counts in array-power metrics: driving (≥ 5 km/h) and the sun above the horizon |
| `persistence_w` | float64 | W | Mean measured array power over the hour before the issue time |
| `clear_sky_w` | float64 | W | pvlib Ineichen clear-sky GHI at the car's position, through the energy model's array power (MOD-02) at 25 °C |
| `forecast_w` | float64, null | W | Open-Meteo GHI and temperature from the latest run issued by the issue time, at the nearest forecast point, through the same array power; only when historical forecasts exist; null where no run covers the valid time |

The forecast baseline needs a `km` column in the historical forecast files (each point's route km,
WX-02) to match points to the car. It scores one weather model at a time (`--model` picks one when the
files hold several); rows repeated across files count once. Array power uses the `--car` profile,
which must be the car that produced the telemetry. Metrics (`evaluate/metrics.py`) compare models only on rows
where every model has a value: the command scores persistence and clear sky on every daylight
driving row, then all three on the rows the forecast covers.

## `data/forecasts/stations/previous_runs.parquet` (v1)

Past forecasts at the BoM stations over the reference window, from the Open-Meteo Previous Runs API,
built by `python -m solar_race_planner.ingest.previous_runs` (AI-02). One row per
`(station_id, time_utc, model, lead_days)`; hours a run did not cover are left out. The raw response
is cached in `data/forecasts/stations/raw/` (pass `--refresh` to download again).

| Column | Type | Unit | Meaning |
|---|---|---|---|
| `station_id` | int32 | | As in `stations.parquet` |
| `time_utc` | timestamp (UTC) | | End of the hour |
| `step_minutes` | int | min | `60` |
| `model` | string | | Open-Meteo model: `ecmwf_ifs025`, `gfs_seamless` or `icon_seamless` (ACCESS-G keeps no previous runs) |
| `lead_days` | int8 | days | The value from the run made this many days earlier (`previous_dayN`), 1–3 |
| `shortwave_radiation` | float | W/m² | GHI, mean over the preceding hour |
| `cloud_cover` | float | % | Total cloud cover |

## `data/models/ghi_bias.txt` and `.json` (v1)

The daily GHI bias correction (AI-02), built by `python -m solar_race_planner.correct.ghi_bias`. The
`.txt` is a LightGBM model (load with `lightgbm.Booster(model_file=...)`) that predicts
`correction_mj_m2` = BoM station total − forecast total for a local day, in MJ/m². The `.json` records
its `features` in order, the weather `models` in category order, `params`, the `locked_days` and
`buffer_days` it never saw, its `train_days` and `rows`, its `inputs`, `built_at` (UTC) and
`git_sha` (`-dirty` when run with uncommitted changes).

## `data/evaluation/ghi_bias.parquet` (v1)

Written with the model: one row per training `(station_id, date, model, lead_days)`, plus the locked
days only when run with `--open-locked`.

| Column | Type | Unit | Meaning |
|---|---|---|---|
| `station_id`, `model`, `lead_days` | | | As above |
| `date` | timestamp | local day | The day of the station total (race timezone, `reference_race.timezone`; a day when the clocks change has 23 or 25 hours) |
| `forecast_mj_m2` | float64 | MJ/m² | Forecast GHI summed over the local day (whole days only) |
| `cloud_cover_pct` | float64 | % | Mean forecast cloud cover while the forecast sun is up |
| `clear_sky_mj_m2` | float64 | MJ/m² | pvlib Ineichen clear-sky total at the station (AI-01 clear-sky baseline) |
| `noon_elevation_deg` | float64 | degrees | Highest sun elevation that day |
| `measured_mj_m2` | float64 | MJ/m² | BoM station total |
| `persistence_mj_m2` | float64, null | MJ/m² | The station's total `lead_days` + 1 days earlier, the last full day before the run (AI-01 persistence baseline) |
| `correction_mj_m2` | float64 | MJ/m² | `measured_mj_m2` − `forecast_mj_m2`, the target |
| `split` | string | | `train` or `locked` |
| `corrected_mj_m2` | float64 | MJ/m² | Forecast plus the predicted correction: out-of-fold (5 contiguous blocks of days, each predicted by a model that saw neither it nor the day either side) for `train`, the final model for `locked` |

`data/evaluation/ghi_bias_importance.csv` lists each feature's `gain` and `splits` in the final model.

## `data/models/model_weights.json` (v1)

Per-lead weights for the weather models' daily GHI at the BoM stations (AI-04), learned by
`python -m solar_race_planner.correct.model_weights` from the same files as the bias model. For each
lead day the weights are ≥ 0 and sum to 1 (constrained least squares), so they mix the models without
rescaling them. Keep them only if they beat the best single model on the locked days.

| Field | Type | Meaning |
|---|---|---|
| `models` | string[] | The models mixed (Open-Meteo names); ACCESS-G keeps no previous runs, so it is not one |
| `leads` | `{lead_days: {weights: {model: number}, best_single: string}}` | Weights per lead day, and the single model with the lowest RMSE on the training days |
| `cv_rmse` | `{column: MJ/m²}` | Cross-validated RMSE of the weighted mix, the best single model and the plain mean |
| `locked_days`, `buffer_days`, `train_days` | | Days never used, and the training span |
| `inputs`, `built_at`, `git_sha` | | What produced it |

`data/evaluation/model_weights.parquet` has one row per training `(station_id, date, lead_days)`
(plus the locked days with `--open-locked`): each model's daily forecast total in MJ/m² under its
model name, `measured_mj_m2`, `split`, and the out-of-fold `weighted_mj_m2`, `best_single_mj_m2` and
`equal_mj_m2` (the plain mean of the models).

## `data/models/nowcast.json` (v1)

The live nowcast blend (AI-03), tuned by `python -m solar_race_planner.correct.nowcast`. For a lead
time L up to `horizon_minutes`, the forecast irradiance (or array power) becomes
`forecast × (1 − w) + clearness × clear sky × w` with `w = exp(−L / tau_minutes)`; beyond it, the
forecast alone. Clearness is the car's measured ÷ modelled clear-sky array power, a rolling median
over `window`, counted only while driving with the sun at or above `min_elevation_deg`, clipped to
`[0, max_clearness]`; where it is unknown, the forecast is kept.

| Field | Type | Meaning |
|---|---|---|
| `tau_minutes` | number, null | The decay constant chosen; null means hold the clearness for the whole horizon |
| `horizon_minutes`, `window`, `min_elevation_deg`, `max_clearness` | | As above (120, `15min`, 10, 1.2) |
| `rmse_by_tau` | `{tau: W}` | Array-power RMSE of each τ tried, on the exploring days |
| `exploring_days`, `locked_days` | string[] | Local race days tuned on, and the days never used (docs/test-plan.md) |
| `inputs`, `built_at`, `git_sha` | | What produced it |

## `data/evaluation/nowcast.parquet` (v1)

The `data/evaluation/baselines.parquet` columns for daylight driving rows, issued every 15 min at
leads of 15, 30, 60, 90 and 120 min, plus:

| Column | Type | Unit | Meaning |
|---|---|---|---|
| `clearness` | float64, null | | Clearness known at the issue time |
| `split` | string | | `explore`, or `locked` only when run with `--open-locked` |
| `nowcast_w` | float64 | W | The blend with the chosen τ |

## `data/forecasts/live/` and `GET /forecast/status` (v1)

The forecast being served, refreshed after every model run by
`python -m solar_race_planner.ingest.forecast_refresh` (WX-07; `--loop` to keep going):

- `forecast_<issue_time>.parquet`: each refresh's forecast, as in `forecast_<issue_time>.parquet` above
  (one model, default `ecmwf_ifs`, with its ensemble's quantile columns), written only once validated.
- `latest.json`: the last good forecast, moved in one rename only after the file is written and the
  database updated: `file`, `issued_at` (ISO 8601 UTC, the model run), `rows` (database rows),
  `written_at`.
- the database table `weather_forecasts` gets the same forecast, one row per point and hour at the
  point's route km, all in one transaction; `issued_at` is the model run (the fetch time if unknown).
  The newest 8 issues are kept. Rows missing GHI, wind or temperature are left out; a missing band is 0.

A failed or invalid fetch, or a database error, changes none of these: the last good forecast stays
served. A refresh that finds the same model run again stores nothing, except that it puts the last
good forecast back into a database that lost it (a new or reset one). Storing an issue replaces any
rows of the same issue, so it is never duplicated.

`GET /forecast/status` (no plan needed): `{"issue_time_utc": "2025-08-24T00:00:00Z", "age_hours": 5.2}`,
the newest stored issue and its age now; both `null` before the first forecast. The web app's banner
(FE-09) can use it; `GET /forecast` also carries `issue_time_utc`, but only once there is a plan.

## `data/forecasts/historical/{evening_before,morning_of}/forecast.parquet` (v2)

What the forecast said at the time, for every hour of the reference race window
(`reference_race` in the race config: BWSC 2025 ± 4 weeks), at the forecast points
(`data/route/forecast_points.parquet`, WX-02). Built by
`python -m solar_race_planner.ingest.historical_forecasts` (WX-05) for back-tests. One row per
`(point_id, time_utc)`, one model (default `best_match`, `--model` to change). **The columns and
units of `data/forecasts/forecast.parquet` (v2) above, plus `km`**:

| Column | Meaning here |
|---|---|
| `model_run_utc` | The run the value most likely came from: the last 00/06/12/18 UTC start at least 24 h (`evening_before`) or 1 h (`morning_of`) before `time_utc`. The archives do not say which run it was |
| `issue_time_utc` | When that run was public: `model_run_utc` + the model's publish delay (GFS, ICON 5 h; UKMO 6 h; ECMWF and `best_match` 8 h; `--publish-delay-hours` to change). Back-tests take it as "known from", so they never use a forecast before it was published (live files: when the batch was fetched) |
| `km` | The point's route km, from `forecast_points.parquet`, to match the car's position |

| Folder | Open-Meteo source | Lead from the run's start | Lead from publication (`time_utc` − `issue_time_utc`, `best_match`) |
|---|---|---|---|
| `evening_before/` | Previous Runs API, `<variable>_previous_day1`: what the model predicted at least 24 h before | 24–29 h | 16–21 h: the plan made the night before |
| `morning_of/` | Historical Forecast API: the first hours of each run, stitched | 1–6 h | below 0: published after the hour it forecasts. A best case, close to what happened, not a forecast anyone could plan with |

**Notes:**
- **One folder per file, never read together:** each holds, for a run, only the hours at its own
  lead. Read together, one run would seem to cover hours 1–6 and 24–29, and interpolation would
  invent the hours between. Readers that take every `*.parquet` in a folder get one variant only.
- **Say the lead time in the back-test report.** The publish delays are the upper end of what the
  providers take, so a back-test errs on the safe side.
- **Specific runs** (a run by its start time) are not available for 2025 from Open-Meteo, so a
  morning cutoff cannot be matched exactly.
- **Caching:** raw JSON under `data/forecasts/historical/raw/`, kept for good (the archives do not
  change). The window is asked for 14 days and 60 points at a time.

## API: `POST /scenarios` (draft)

The what-if page (FE-05) sends up to three scenarios as `{"scenarios": [...]}`; BE-05 answers
`{"plans": [...]}`, one plan per scenario in the same order, each in the `/plan` shape. The page
lets the user cancel a run (it aborts the request). Mocked like the others until BE-05 exists.

| Field | Type | Meaning |
|---|---|---|
| `start_soc` | number | Battery at the start, 0–1 |
| `weather_shift_h` | number | The clouds this many hours earlier (−1) or later (+1) than forecast |
| `weather` | `p10` \| `p50` \| `p90` | Plan on the pessimistic, median or optimistic forecast |
| `cda_factor` | number | Drag against the car profile, 0.9–1.1 |
| `strategy` | `planned` \| `constant` | The optimiser's speeds, or the planned average speed held all race |

The body also carries `car`, as for `/replan`.

## API: `POST /assistant` (draft)

The plan explainer (AI-05): a question in plain language, answered with numbers from the plan's tools
only. Body `{"question": "..."}` (1–500 characters). With `GEMINI_API_KEY` set, Google Gemini answers by
calling the tools; without it, or when the Gemini API fails, fixed templates answer the demo questions
(why the plan drives as it does at a km, clouds earlier or later, a plan summary) and decline the rest.
The tools read the latest stored plan (what `GET /plan` serves) and the forecast along it; `run_scenario` re-plans with `plan_race` from that plan's start. Without a plan the tools say so.

| Field | Type | Meaning |
|---|---|---|
| `answer` | string | The reply, two to five sentences |
| `mode` | `live` \| `offline` | Gemini, or the canned templates |
| `grounded` | boolean | Every number in `answer` is in a tool result or the question; an answer that fails twice is withheld |
| `sample` | boolean | Built on sample data, not a real plan |
| `tool_calls` | `{tool, input, result}[]` | Every tool call made, to trace an answer; also logged by the API |
| `note` | string, null | Why it is offline (no key, the API failed, or a cap on paid calls was reached), or why an answer was withheld |

## The car profile in requests (draft)

`POST /replan` and `POST /scenarios` carry the user's car as `car`, in the shape of
`configs/car.reference.yaml` (`name`, `mass_kg`, `cda_m2`, `crr`, `drivetrain_eff`, `max_speed_kmh`,
`array.{area_m2, efficiency, temp_coeff_per_c}`, `battery.{capacity_wh, min_soc, charge_eff,
discharge_eff}`; fractions as 0–1). The Car page (FE-08) keeps it in the browser only, so the
server must plan with it and not store it. The page checks the ranges in `frontend/src/lib/car.ts`;
MOD-01's validation should use the same ones.

## API: `GET /layers/{name}`

A raster layer the map (FE-11) draws under the route; `name` is `landcover` or `z0` (anything
else is 422; 502 when the tile service can't be reached). It answers:

| Field | Type | Meaning |
|---|---|---|
| `name` | string | As asked |
| `tiles` | string[] | XYZ templates (`{z}/{x}/{y}`), 256 px; they may expire, so the page asks again on each pick |
| `minzoom` | number | No tiles below this zoom (WorldCover: 6) |
| `attribution` | string | The dataset's credit, plain text and short (shown in the map's corner) |
| `attribution_url` | string | Where the credit links to |
| `legend` | `{label, color}[]` | Colours as `#rrggbb`, in the order shown |

The tiles are ESA WorldCover 2021 (10 m, CC BY 4.0), rendered on request by Microsoft Planetary
Computer (no key): the API registers the mosaic, again once an hour, and colours it per class.
`landcover` uses ESA's class colours; `z0` colours each class by the roughness the planner gives it
(`WORLDCOVER_CLASSES` in `model/wind.py`, DAT-05), one step per distinct value, so the map and the
plan agree. Earth Engine or TiTiler tiles (SCRUM-45) can replace the source without changing this
shape. With `VITE_API_MOCK=true` the browser asks Planetary Computer itself (`frontend/src/mocks/layers.ts`).

## API: `POST /api/v1/telemetry` & `GET /api/v1/telemetry/latest`

Live telemetry input adapter writing to and reading from the `telemetry_readings` table.
`POST /api/v1/telemetry` requires `Authorization: Bearer <token>` or `X-Telemetry-Token: <token>`
matching `TELEMETRY_TOKEN`.

| Field | Type | Unit / Range | Meaning |
|---|---|---|---|
| `timestamp` | string | ISO 8601 datetime | Observation time (normalized to UTC) |
| `km` | number, optional | km ≥ 0 | Route distance from start; required if `lat`/`lon` are omitted |
| `lat`, `lon` | number, optional | degrees (WGS84) | GPS coordinates (must be paired); required if `km` is omitted |
| `soc` | number | 0.0–1.0 | Battery state of charge |
| `array_power_w` | number | W ≥ 0 | Measured solar array power |
| `speed_kmh` | number, optional | km/h ≥ 0 | Vehicle speed |
| `motor_power_w` | number, optional | W ≥ 0 | Motor power draw |

CSV-drop ingestion (`python -m solar_race_planner.ingest.telemetry`, configured via
`TELEMETRY_DROP_DIR`) reads `*.csv` files with the same fields, validates each row against the
same schema, deduplicates, and updates the store.
