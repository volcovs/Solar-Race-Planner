# Data contracts

Freeze these by the end of week 1. Changing a column after that needs a version
bump and a note in the team channel.

All tables are (Geo)Parquet, rasters are COGs. Times are UTC. Distances are km
from the start line.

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

## `data/route/segments.parquet` (v2)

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

v2 added `control_stop` and `control_stop_name`. The command refuses a route line that doesn't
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


## API: `GET /plan` and `GET /forecast` (draft)

What the race timeline (FE-03) reads; BE-04 serves them. Until it does, the frontend answers
both from `frontend/src/mocks/` with made-up numbers; build it with `VITE_API_MOCK=false` to
call the real API. The TypeScript types are in `frontend/src/lib/plan.ts`.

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
| `model`, `issue_time_utc` | string | Which forecast |
| `km` | number[] | Samples along the route |
| `ghi_w_m2` | number[] | Global horizontal irradiance, W/m² |
| `headwind_ms` | number[] | Wind along the route, m/s: + against the car, − behind it |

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

## `data/forecasts/forecast.parquet` (v2)

Multi-model, multi-point weather forecast sampled along the route from the Open-Meteo Forecast API.
Parquet, one row per `(point_id, time_utc, model)`. Produced by `OpenMeteoClient.fetch_forecast`,
which returns this table as a DataFrame.

v2 added `model_run_utc` and switched the client from a single `model` string to `models`
(default: `ecmwf_ifs`, `gfs_seamless`, `icon_seamless`, `ukmo_seamless`).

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
- **Attribution (CC BY 4.0):** show "Weather data by Open-Meteo.com", with a link, wherever the data is shown.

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

## The car profile in requests (draft)

`POST /replan` and `POST /scenarios` carry the user's car as `car`, in the shape of
`configs/car.reference.yaml` (`name`, `mass_kg`, `cda_m2`, `crr`, `drivetrain_eff`, `max_speed_kmh`,
`array.{area_m2, efficiency, temp_coeff_per_c}`, `battery.{capacity_wh, min_soc, charge_eff,
discharge_eff}`; fractions as 0–1). The Car page (FE-08) keeps it in the browser only, so the
server must plan with it and not store it. The page checks the ranges in `frontend/src/lib/car.ts`;
MOD-01's validation should use the same ones.

## API: `GET /layers/{name}` (draft)

A raster layer the map (FE-11) draws under the route; `name` is `landcover` or `z0`. BE-10 answers:

| Field | Type | Meaning |
|---|---|---|
| `name` | string | As asked |
| `tiles` | string[] | XYZ templates (`{z}/{x}/{y}`), 256 px; they may expire, so the page asks again on each pick |
| `minzoom` | number | No tiles below this zoom (WorldCover: 6) |
| `attribution` | string | The dataset's credit, plain text and short (shown in the map's corner) |
| `attribution_url` | string | Where the credit links to |
| `legend` | `{label, color}[]` | Colours as `#rrggbb`, in the order shown |

Until BE-10 exists, the mock asks Microsoft Planetary Computer for ESA WorldCover 2021 (10 m,
CC BY 4.0) tiles in the browser, and colours z0 by land-cover class with provisional values
(DAT-05 owns the table).
