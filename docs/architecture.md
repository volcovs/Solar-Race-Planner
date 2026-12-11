# Architecture, stack and data flow

## General

The project is a **modular monolith with a batch pipeline**: five stages, each with its own
folder under `src/solar_race_planner/`. Stages exchange files (GeoParquet) or database rows with
documented schemas ([data-contracts.md](data-contracts.md)), so any stage can be replaced or
stubbed without breaking the others.

| Box | What it does here | Tool |
|---|---|---|
| **Ingest** | Build the route and its 100 m segments; sample elevation and 10 m land cover along it; fetch forecasts along the route | OpenStreetMap, Google Earth Engine, Open-Meteo REST |
| **Correct and model** | Correct forecasts (AI); run the energy model and the speed optimiser under the race rules | pvlib, NumPy dynamic programming, LightGBM |
| **Store** | Route, forecasts, plans, jobs and telemetry in PostGIS; GeoParquet files for local work | PostgreSQL + PostGIS, Alembic |
| **Serve** | Plans, forecasts and route as JSON; map layers as tile URLs | FastAPI; Microsoft Planetary Computer tiles |
| **Web app** | Overview, plan, map and timeline, re-plan, what-if, car profile, plan explainer | React + Vite + TypeScript, MapLibre, ECharts |

```mermaid
flowchart LR
  I["1 · Ingest<br/>OSM · Open-Meteo · ESA WorldCover · BoM"] --> P["2 · Correct & model<br/>bias model · nowcast · energy model · planner"]
  P --> S["3 · Store<br/>PostGIS + GeoParquet"]
  S --> V["4 · Serve<br/>FastAPI"]
  V --> F["5 · Web app<br/>React + MapLibre"]
```

## Design principles

1. **Hosted for the demo, offline-capable for the race.** The main deployment is hosted, so
   anyone can open it. Along the outback route there is little mobile signal, so the same
   containers also run on one laptop in the support car, and the web app keeps working offline
   once opened; internet then only refreshes forecasts.
2. **Files between stages.** Each stage reads and writes GeoParquet or database rows with a
   documented schema. A broken stage never breaks the others, and any stage can be replaced by
   a stub.
3. **Traceable.** Every output records its sources: the data set IDs, the forecast issue time,
   the car-profile hash and the git SHA that produced it.
4. **Generic car.** All car-specific numbers live in one car profile. No team, car or data
   source is hard-coded.
5. **Plan, then re-plan.** The same planner runs before the race (full route) and during it
   (remaining route from the current km, time and battery).

## The stages in the code

### 1. Ingest: `ingest/`

| Step | Module | Output |
|---|---|---|
| Route from OpenStreetMap: shortest road path between the race's waypoints, joined into one line | `route.py` | `data/route/route.parquet` |
| 100 m segments with geodesic km, heading, speed limit and town flag; control stops placed on the route | `segments.py`, `speed_limits.py`, `control_stops.py` | `data/route/segments.parquet`, `control_stops.parquet` |
| Elevation and slope per segment (Earth Engine) | `elevation.py` | columns in `segments.parquet` |
| Roughness length z0 per segment from ESA WorldCover 10 m, road masked out | `roughness.py` | columns in `segments.parquet` |
| Roadside tree-cover fraction per segment (WorldCover, optional Sentinel-2 NDVI) | `tree_cover.py` | `tree_frac` in `segments.parquet` |
| Forecast points: start, stops, wind hazards and towns, plus about one every 15 km | `forecast_points.py` | `data/route/forecast_points.parquet` |
| Multi-model weather forecasts at those points (ECMWF, GFS, ICON, UKMO via Open-Meteo), cached | `open_meteo.py` | `data/forecasts/` |
| Ensemble members reduced to P10/P50/P90 bands | `open_meteo_ensemble.py` | quantile columns in the forecast |
| Forecast file contract: writer and validator every forecast file must pass | `forecast_contract.py` | exit code 1 on a bad file |
| Live forecast refresh: loads the route into an empty database, stores each new forecast and makes a plan on it | `forecast_refresh.py` | `data/forecasts/live/`, `weather_forecasts`, `plans` |
| Forecasts as issued for the reference race (evening before, morning of), for a fair back-test | `historical_forecasts.py` | `data/forecasts/historical/` |
| BoM ground-station solar exposure along the route, and past forecasts there | `stations.py`, `previous_runs.py` | `data/stations/`, `data/forecasts/stations/` |
| Weather on each segment at the time the car gets there (linear in time, inverse-distance in space) | `interpolate.py` | in memory, for the model |
| Live telemetry from a CSV drop folder | `telemetry.py` | `telemetry_readings` table |

### 2. Correct and model: `correct/`, `evaluate/`, `model/`

- **Forecast correction (AI).**
  - `correct/ghi_bias.py`: a LightGBM model that learns the forecast's daily irradiance error at
    the BoM stations.
  - `correct/model_weights.py`: mixes the weather models per lead day.
  - `correct/nowcast.py`: blends the car's own measured sunlight into the next two hours.

  Locked test days are never trained on ([test-plan.md](test-plan.md),
  [model-card.md](model-card.md)).
- **Evaluation.**
  - `evaluate/baselines.py` scores persistence, clear-sky and raw-forecast predictions of array
    power on the reference race, so every model has a bar to beat.
  - `evaluate/tree_shading.py` measures whether low-sun roadside shading improves that
    back-test.
- **Energy model.** `model/model.py`, per segment and speed:
  - power out: aerodynamic drag with the headwind, rolling resistance and climbing, through
    the drivetrain;
  - power in: the solar array, using pvlib's sun position, irradiance on the array and cell
    temperature;
  - the battery takes the difference, through its charge and discharge efficiency.

  `model/wind.py` scales the 10 m forecast wind down to car height using each segment's z0,
  and splits it into headwind and crosswind.
- **Race rules.** `model/race_rules.py` reads `configs/race.bwsc.yaml` and answers one question:
  "the car is at km *x* at time *t*, what happens next?" The answer is to drive, stop at a
  control stop, stop for the night, or charge in the static windows.
- **Planner.** `model/planner.py` is what the API runs, for a full plan, a re-plan from live
  state and every what-if scenario alike:
  - `model/optimiser.py` runs dynamic programming over stage × SoC and picks one speed per
    stage (about 25 km), under the energy model and race rules, keeping the battery at or above
    `min_soc`;
  - `model/forecast_loop.py` checks the plan against the forecast at its own arrival times and
    plans again with a margin until the two agree;
  - `model/risk.py` drives the same speeds and stops on the P10 and P90 forecasts, giving the
    SoC band and whether the plan is still safe under P10.

  `model/plan_bridge.py` turns the stored route, forecast and race config into the planner's
  inputs, and the plan back into what the API returns. With no route or forecast in the
  database, the planner uses the config's corridor under clear skies and says so in
  `provenance`.

### 3. Store: `storage/`, `migrations/`

PostgreSQL with PostGIS (Docker locally, Northflank when hosted), managed by Alembic:

| Table | Holds |
|---|---|
| `route_segments` | One row per 100 m segment: km, position (PostGIS point), elevation, slope, heading, speed limit, z0, control stop |
| `weather_forecasts` | One row per forecast point × valid time × issue: irradiance (with P10/P90), wind, temperature, source |
| `plans`, `plan_segments` | A plan's summary and its per-segment speed, arrival time and SoC band |
| `jobs` | Background plan jobs: status, request, result, error |
| `telemetry_readings` | Live position, speed, SoC and array power |
| `backtest_results` | Back-test scores |

All reads and writes go through `storage/access.py`. `storage/parquet_io.py` moves route segments
between the database and GeoParquet for offline work.

### 4. Serve: `serve/`

FastAPI, documented at `/docs`; the endpoints are listed in
[data-contracts.md](data-contracts.md#api-endpoints-at-a-glance). Two groups:

- **Web app endpoints, at the root.** These are what the frontend calls, in the shapes of
  `frontend/src/lib/*.ts`. Read responses are cached in memory per data version (gzip, ETag and
  `304 Not Modified`), so a repeat request costs one small query.
- **`/api/v1`.** Raw rows and files for other clients: route segments, forecasts, stored plans
  and their CSV/PDF export, and telemetry.

Plan jobs run in the background and are stored in the `jobs` table, so a finished job survives
a restart. The plan explainer (`POST /assistant`, `assistant/`) answers questions from the latest
stored plan, using Gemini when a key is set.

The map layers (`GET /layers/{landcover|z0}`) are ESA WorldCover tiles rendered by Microsoft
Planetary Computer, which needs no key. Earth Engine or TiTiler can replace it without changing
`/layers`.

### 5. Web app: `frontend/`

React, Vite and TypeScript, MapLibre for the map and ECharts for the charts. It calls the API for
everything. With `VITE_API_MOCK=true` it uses in-browser stand-ins instead (`frontend/src/mocks/`),
so it runs without a backend for tests and demos.

| Page | What it shows | Calls |
|---|---|---|
| **Overview** (`/`) | Finish time, the day-by-day plan and a sketch of the route | `/plan`, `/route` |
| **Plan** (`/plan`) | Stage-by-stage targets: speed, arrival time and battery at each stop. It keeps the phone screen on. | `/plan` |
| **Map** (`/map`) | Route on a map, with a timeline of speed, SoC, sunlight and wind along it. Land cover or z0 can be shown underneath. | `/route`, `/plan`, `/forecast`, `/layers/*` |
| **Re-plan** (`/replan`) | Enter (or locate) where the car is, the time and the battery level, and get a new plan to the finish | `/plan`, `/route`, `POST /replan` |
| **What-if** (`/what-if`) | Up to three scenarios side by side, B and C compared with A | `POST /scenarios` |
| **Car** (`/car`) | The car profile: mass, drag, tyres, array, battery. It is kept in this browser only and sent with each plan request. | none |

It is an installable app that works offline: its service worker
(`frontend/src/service-worker.js`) keeps the app, the last plan and forecast, and the map tiles
already seen. A banner shows when the app is offline and how old the forecast is.

## Data flow

```mermaid
flowchart LR
  subgraph Sources["Open data sources"]
    OSM["OpenStreetMap<br/>road geometry, speed limits"]
    DEM["Copernicus DEM 30 m<br/>(Earth Engine)"]
    LC["ESA WorldCover 10 m<br/>land cover"]
    S2["Sentinel-2 L2A 10 m<br/>race-month NDVI (optional)"]
    OM["Open-Meteo<br/>forecast · ensemble · historical forecast"]
    ST["BoM ground stations<br/>ground truth"]
  end

  subgraph Prep["Offline preparation (once)"]
    SEG["Route segmenter<br/>100 m segments, km, heading"]
    ATTR["Segment attributes<br/>grade · roughness z0 · limits · stops"]
  end

  subgraph Live["Refreshed every model run"]
    WXP["Forecast pipeline<br/>sample · quantiles · cache"]
    AIC["AI correction<br/>bias model · live nowcast blend"]
  end

  subgraph Core["Strategy core"]
    EM["Energy model<br/>aero · rolling · grade · solar · battery"]
    OPT["Speed optimiser<br/>DP over stage × SoC + race rules"]
  end

  CAR["Car profile<br/>(YAML)"]
  TEL["Telemetry<br/>(optional: km, SoC, array power)"]
  API["Serve<br/>FastAPI · PostGIS"]
  UI["Web app<br/>map · timeline · plan · what-if"]
  LLM["Plan explainer<br/>(LLM with tool use)"]

  OSM --> SEG --> ATTR
  DEM --> ATTR
  LC --> ATTR
  S2 -.-> ATTR
  OM --> WXP --> AIC
  ST --> AIC
  ATTR --> EM
  AIC --> EM
  CAR --> EM
  EM --> OPT
  TEL --> AIC
  TEL --> OPT
  OPT --> API
  ATTR --> API
  AIC --> API
  API --> UI
  API <--> LLM
  UI <--> LLM
```

## What happens when you plan

A full plan runs as a background job; the forecast refresh makes one after every new forecast,
and `POST /plan/run` starts one by hand.

```mermaid
sequenceDiagram
  participant UI as Web app
  participant API
  participant DB as PostGIS
  participant P as Planner
  UI->>API: POST /plan/run (start km, time, SoC, car)
  API->>DB: store job (queued)
  API-->>UI: 202 + /jobs/{id}
  API->>P: run in background
  P->>DB: route segments + newest forecast
  loop until arrival times agree with the forecast
    P->>P: DP over stage × SoC under race rules
    P->>P: check the plan on the forecast at its own arrival times
  end
  P->>P: SoC band on P10 / P50 / P90, "safe under P10?"
  P->>DB: plan, plan segments, job result (completed)
  UI->>API: GET /plan, /forecast
  API-->>UI: latest plan + weather at planned arrival times
```

Re-plan (`POST /replan`) and what-if (`POST /scenarios`) run the same planner directly and return
within seconds. They are not stored, so the latest stored plan stays there to compare with.

## Repository layout

```
Solar-Race-Planner/
  src/solar_race_planner/
    ingest/      route, segments, speed limits, stops, elevation, roughness, tree cover, forecasts, stations, telemetry
    correct/     forecast bias model, model weights, live nowcast (AI)
    evaluate/    baselines, tree shading, shared error metrics
    model/       car profile, energy model, wind, race rules, optimiser, forecast loop, risk, planner, demos
    assistant/   plan explainer (LLM with tool use, canned answers without a key)
    storage/     database connection, ORM models, data access, Parquet import/export
    serve/       FastAPI app, routers, schemas, services (plan export), response views and cache, job runner
  migrations/    Alembic schema migrations
  frontend/      React + Vite + TypeScript web app, Vitest tests
  tests/         Python tests, one folder per stage
  configs/       car.reference.yaml (placeholder car), race.bwsc.yaml (route, rules, stops)
  data/          local data (git-ignored, except the route files the app starts from)
  docs/          architecture, development, contracts, testing, deployment, model card
  .github/       CI, deploy and release workflows, PR template
  Dockerfile, docker-compose.yml, requirements.txt (pinned runtime), pyproject.toml
  README.md      introduction; .env.example: settings, copy to .env (git-ignored)
```
