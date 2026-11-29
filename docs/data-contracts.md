# Data contracts

Freeze these by the end of week 1. Changing a column after that needs a version
bump and a note in the team channel.

All tables are stored in PostGIS / (Geo)Parquet, rasters are COGs. Times are UTC. Distances are km
from the start line (Darwin).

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

## `data/forecasts/forecast.parquet` (v1)

Multi-point weather forecast sampled along the route from the Open-Meteo Forecast API
(SCRUM-28). Parquet, one row per `(point_id, time_utc)`. Produced by
`OpenMeteoClient.fetch_forecast`, which returns this table as a DataFrame.

| Column | Type | Meaning |
|---|---|---|
| `point_id` | string | Identifier of the route sample point, as given by the caller (`str(RoutePoint.point_id)`) |
| `time_utc` | timestamp (UTC) | Valid time of the forecast step |
| `step_minutes` | int | Step / averaging length in minutes (`15` or `60`) |
| `shortwave_radiation` | float | GHI, W/m² — **average over the preceding `step_minutes`**, not instantaneous |
| `direct_normal_irradiance` | float | DNI, W/m² — **average over the preceding `step_minutes`**, not instantaneous |
| `diffuse_radiation` | float | DHI, W/m² — **average over the preceding `step_minutes`**, not instantaneous |
| `wind_speed_10m` | float | Wind speed at 10 m, **m/s** (always requested with `wind_speed_unit=ms`) |
| `wind_direction_10m` | float | Wind direction at 10 m, degrees 0–360, direction the wind blows from |
| `wind_gusts_10m` | float | Wind gusts at 10 m, **m/s** |
| `temperature_2m` | float | Air temperature at 2 m, °C |
| `cloud_cover` | float | Total cloud cover, % (0–100) |
| `model` | string | Model **requested** (e.g. `best_match`), not necessarily the model actually used |
| `issue_time_utc` | timestamp (UTC, unit `s`) | When this batch was **fetched** (cache time for cached batches), not the model run time |
| `request_url` | string | Full Open-Meteo request URL used to produce the row |

**Notes:**
- **Irradiance averaging:** values are means over the **preceding** `step_minutes`
  (e.g. `01:00` with `step_minutes=60` is the mean of `00:00–01:00`). Downstream solar
  models (`pvlib`) must use `step_minutes` to apply the midpoint offset.
- **15-minute availability:** native 15-minute data exists only for Europe and North America.
  For Australia the 15-minute values are interpolated from the hourly forecast, so they add
  request weight without new information. The client defaults to `hourly`.
- **Caching:** raw JSON per batch is cached under `data/forecasts/raw/` (key: request URL hash),
  default TTL 30 min (`cache_ttl_seconds=1800`). Use `use_cache=False` or delete the folder
  to force a fresh fetch.

---

# Part 2: Relational Database Schema (PostgreSQL + PostGIS)

## 1. Route segments (`route_segments`)

| Column | Type | Description |
|---|---|---|
| `segment_index` | `int` (unique) | Index from 0 to ~30,000 (100 m steps) |
| `km` | `float` | Distance from start line in Darwin (e.g. 0.0, 0.1, ...) |
| `latitude` | `float` | WGS84 latitude |
| `longitude` | `float` | WGS84 longitude |
| `elevation_m` | `float` | Altitude above sea level in metres (Copernicus DEM) |
| `slope_pct` | `float` | Incline / grade percentage |
| `heading_deg` | `float` | Bearing / heading in degrees (0–360) for wind angle |
| `speed_limit_kmh` | `float` | Local road speed limit (km/h) |
| `roughness_z0` | `float` | Surface roughness length in metres (ESA WorldCover 10m) |
| `is_control_stop` | `bool` | True if this segment is one of the 9 mandatory control stops |
| `control_stop_name` | `str?` | Name of the stop (Katherine, Alice Springs, etc.) |
| `geom` | `Geometry(Point, 4326)?` | PostGIS spatial geometry point |

---

## 2. Weather forecasts (`weather_forecasts`)

| Column | Type | Description |
|---|---|---|
| `issued_at` | `datetime` | When the forecast was published/fetched (UTC) |
| `valid_time` | `datetime` | Target arrival / valid time (UTC) |
| `km` | `float` | Route marker distance (km) |
| `ghi_w_m2` | `float` | Global Horizontal Irradiance ($W/m^2$) |
| `dni_w_m2` | `float` | Direct Normal Irradiance ($W/m^2$) |
| `dhi_w_m2` | `float` | Diffuse Horizontal Irradiance ($W/m^2$) |
| `wind_speed_ms` | `float` | Wind speed at surface ($m/s$) |
| `wind_dir_deg` | `float` | Wind direction in degrees |
| `temp_c` | `float` | Ambient temperature in Celsius |
| `ghi_p10` | `float` | 10th percentile (pessimistic) GHI |
| `ghi_p50` | `float` | 50th percentile (median) GHI |
| `ghi_p90` | `float` | 90th percentile (optimistic) GHI |
| `source` | `str` | Forecast provider or model (e.g. `open-meteo`, `ecmwf`) |

---

## 3. Speed & Energy Plans (`plans` & `plan_segments`)

### `plans`
| Column | Type | Description |
|---|---|---|
| `id` | `uuid` | Plan identifier |
| `created_at` | `datetime` | Generation timestamp (UTC) |
| `car_profile_hash` | `str` | SHA-256 hash of the car configuration YAML |
| `start_km` | `float` | Starting position (0.0 for full race, $>0$ for re-plan) |
| `start_time` | `datetime` | Start departure time (UTC) |
| `start_soc` | `float` | Battery State of Charge at start (0.0 to 1.0) |
| `status` | `str` | Execution status (`completed`, `computing`, `failed`) |
| `safe_under_p10` | `bool` | True if car completes without depleting battery below buffer on P10 |
| `total_time_hours` | `float?` | Simulated total elapsed driving time |
| `finish_eta` | `datetime?` | Estimated time of arrival at finish line (Adelaide) |
| `provenance` | `json` | Metadata trace: git commit, forecast timestamp, parameters |

### `plan_segments`
| Column | Type | Description |
|---|---|---|
| `plan_id` | `uuid` (FK) | Reference to parent plan |
| `segment_index` | `int` | Segment order index |
| `km` | `float` | Distance marker (km) |
| `target_speed_kmh` | `float` | Optimal recommended target speed (km/h) |
| `arrival_time` | `datetime` | Simulated arrival timestamp (UTC) |
| `soc_p50` | `float` | Estimated SoC under median forecast (0.0–1.0) |
| `soc_p10` | `float` | Estimated SoC under pessimistic forecast |
| `soc_p90` | `float` | Estimated SoC under optimistic forecast |
| `solar_power_w` | `float` | Generated solar array power ($W$) |
| `motor_power_w` | `float` | Consumed traction motor power ($W$) |

---

## 4. Backtest results (`backtest_results`)

| Column | Type | Description |
|---|---|---|
| `id` | `uuid` | Run identifier |
| `created_at` | `datetime` | Run timestamp (UTC) |
| `race_year` | `int` | Historical race year (e.g. 2023) |
| `car_profile_hash` | `str` | Car configuration hash |
| `simulated_finish_hours` | `float` | Strategy finishing time |
| `actual_finish_hours` | `float` | Real historical finishing time |
| `delta_hours` | `float` | Simulated minus actual time |
| `provenance` | `json` | Reproducibility metadata |
| `metrics` | `json` | Detailed performance metrics |

---

## 5. Live telemetry (`telemetry_readings`)

| Column | Type | Description |
|---|---|---|
| `id` | `int` | Autoincrement PK |
| `recorded_at` | `datetime` | Timestamp of telemetry packet |
| `km` | `float` | Car location on route |
| `latitude` | `float` | GPS latitude |
| `longitude` | `float` | GPS longitude |
| `speed_kmh` | `float` | Actual car speed |
| `battery_soc` | `float` | Real measured State of Charge |
| `array_power_w` | `float` | Real measured PV generation |
| `motor_power_w` | `float` | Real motor power draw |

---

# Part 3: API Contracts (Client ⇄ Backend)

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
| `km` | number[] | Samples along the route |
| `speed_kmh` | number[] | Target speed at each sample (km/h) |
| `time_utc` | string[] | Arrival time at each sample |
| `soc_p50` | number[] | Expected battery state of charge (0–1) |
| `soc_p10` | number[] | Pessimistic forecast (10th percentile solar) |
| `soc_p90` | number[] | Optimistic forecast (90th percentile solar) |
| `solar_power_w` | number[] | PV generation at that speed and time |
| `motor_power_w` | number[] | Motor draw at that speed, against wind and slope |

`/forecast`: what the weather model predicts along the route for this plan. Samples match `/plan`.

| Field | Type | Meaning |
|---|---|---|
| `issued_at` | string | Model run time |
| `km` | number[] | Matching `/plan.km` |
| `ghi_w_m2` | number[] | Global horizontal irradiance |
| `dni_w_m2` | number[] | Direct normal irradiance |
| `dhi_w_m2` | number[] | Diffuse horizontal irradiance |
| `wind_speed_ms` | number[] | Surface wind speed |
| `wind_dir_deg` | number[] | Wind direction (degrees, from) |
| `temp_c` | number[] | Air temperature |

## API: `POST /replan` (draft)

The re-plan page (FE-06) sends where the car actually is; BE-04 returns a fresh `/plan`. The
page lets the user inspect the differences before accepting.

| Field | Type | Meaning |
|---|---|---|
| `km` | number | Current distance marker (km) |
| `time_utc` | string | When it was there, ISO 8601 UTC (the page asks for local race time and converts) |
| `soc` | number | Battery state of charge then, 0–1 |
| `car` | object | The car profile, as in `configs/car.reference.yaml` (see below) |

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
