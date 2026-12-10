# Solar Race Planner

A **race strategy app for solar cars**. It tells the team **how fast to drive, kilometre by
kilometre**, so the car crosses the route as quickly as possible **without running out of
battery**, using only **free weather forecasts and open satellite and map data**. When the
weather or the car's state changes during the race, it **re-plans in seconds**.

The showcase is the **Bridgestone World Solar Challenge (BWSC)**: about 3,000 km from Darwin to
Adelaide through the outback. Nothing is tied to one team or car: the car is a profile you
edit in the app, and the race is a config file.

- [How it works](#how-it-works)
- [Run it](#run-it)
- [API](#api)
- [Web app](#web-app)
- [Repository layout](#repository-layout)
- [Test, lint and release](#test-lint-and-release)
- [Known gaps](#known-gaps)
- [Documents](#documents) · [Data and licences](#data-and-licences)

---

## How it works

The project is a **modular monolith with a batch pipeline**: five stages, each with its own
folder under `src/solar_race_planner/`. Stages exchange files (GeoParquet) or database rows with
documented schemas ([docs/data-contracts.md](docs/data-contracts.md)), so any stage can be
replaced or stubbed without breaking the others.

```mermaid
flowchart LR
  I["1 · Ingest<br/>OSM · Open-Meteo · ESA WorldCover · BoM"] --> P["2 · Correct & model<br/>bias model · nowcast · energy model · planner"]
  P --> S["3 · Store<br/>PostGIS + GeoParquet"]
  S --> V["4 · Serve<br/>FastAPI"]
  V --> F["5 · Web app<br/>React + MapLibre"]
```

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

  Locked test days are never trained on ([docs/test-plan.md](docs/test-plan.md),
  [docs/model-card.md](docs/model-card.md)).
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
- **Planners.** There are two:
  - `model/planner.py` is the one the API runs. It cuts the route into ~1 km steps and bisects
    on one cruise speed: the highest one whose plan keeps the battery at or above `min_soc` all
    race, easing off into headwinds and capped by the speed limits. It reports state of charge
    on the P10, P50 and P90 forecast bands, and whether the plan is still safe under P10. The
    same function makes a full plan, a re-plan from live state, and every what-if scenario.
    With no route or forecast in the database, it plans on the config's corridor under clear
    skies and says so in `provenance`.
  - `model/optimiser.py` is the speed optimiser (MOD-06). It runs dynamic programming over
    stage × SoC and picks one speed per 10–25 km stage, under the same energy model and race
    rules. Try it with `python -m solar_race_planner.model.demo.run_optimiser`.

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

FastAPI, documented at `/docs`. Two groups of endpoints:

- **Web app endpoints, at the root.** These are what the frontend calls, in the shapes of
  `frontend/src/lib/*.ts`. Read responses are cached in memory per data version (gzip, ETag and
  `304 Not Modified`), so a repeat request costs one small query.
- **`/api/v1`.** Raw rows and files for other clients: route segments, forecasts, stored plans
  and their CSV/PDF export, and telemetry.

Plan jobs run in the background and are stored in the `jobs` table, so a finished job survives
a restart.

### 5. Web app: `frontend/`

React, Vite and TypeScript, MapLibre for the map and ECharts for the charts. It is an
installable app that works offline (see [Web app](#web-app)). It calls the API for everything.
With `VITE_API_MOCK=true` it uses in-browser stand-ins instead (`frontend/src/mocks/`), so it
runs without a backend for tests and demos.

### What happens when you plan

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
  P->>P: cruise speed under race rules, SoC on P10/P50/P90
  P->>DB: plan, plan segments, job result (completed)
  UI->>API: GET /plan, /forecast
  API-->>UI: latest plan + weather at planned arrival times
```

Re-plan (`POST /replan`) and what-if (`POST /scenarios`) run the same planner directly and return
within seconds. They are not stored, so the latest stored plan stays there to compare with.

---

## Run it

You need Python 3.12, Node 22 and, for the full stack, Docker.

### Install, once

```bash
cp .env.example .env
python3.12 -m venv .venv
source .venv/bin/activate              # Windows: .venv\Scripts\activate
pip install -e ".[dev,geo,model]"      # geo: data pipeline; model: pvlib, LightGBM (planner, AI)
cd frontend && npm ci && cd ..
```

Settings: `SRP_DATABASE_URL`, `SRP_DATA_DIR`, `SRP_CORS_ORIGINS` and, for telemetry,
`TELEMETRY_TOKEN` (see `.env.example`). Docker Compose reads them from `.env`, which is
git-ignored. When you run the API or Alembic directly, export them in the shell. Unset, the
database defaults to the local Docker one. Never commit real values.

### Build the data

This step needs the network. Outputs go to `data/`, which is git-ignored.

```bash
python -m solar_race_planner.ingest.route             # route from OpenStreetMap → data/route/route.parquet
python -m solar_race_planner.ingest.segments          # 100 m segments, stops, speed limits, towns → data/route/segments.parquet, control_stops.parquet
python -m solar_race_planner.ingest.forecast_points   # forecast points → data/route/forecast_points.parquet
python -m solar_race_planner.ingest.forecast_contract validate data/forecasts/forecast_*.parquet   # check forecast files (exits 1 on an error)
python -m solar_race_planner.ingest.stations          # BoM solar stations → data/stations/ (daily files from BoM by hand, see docs/data-contracts.md)
python -m solar_race_planner.ingest.historical_forecasts   # forecasts as issued for the reference race → data/forecasts/historical/
python -m solar_race_planner.ingest.forecast_refresh      # the live forecast → data/forecasts/live/ and the database; --loop: after every model run (docker compose runs it)
```

Elevation, roughness and tree cover use Google Earth Engine (`pip install -e ".[gee]"` and a
key; see `ingest/gee.py`):

```bash
python -m solar_race_planner.ingest.elevation
python -m solar_race_planner.ingest.roughness
python -m solar_race_planner.ingest.tree_cover
```

### Try the optimiser

This needs no data and no network, but does need the `dev` and `model` extras:

```bash
python -m solar_race_planner.model.demo.run_optimiser   # plans a made-up route next to constant speeds; prints and plots the plan
```

### Train and score the models (optional)

These need the `model` extra. `--car` is the car profile that drove the reference race.

```bash
python -m solar_race_planner.evaluate.baselines --car <car.yaml>   # → data/evaluation/baselines.parquet
python -m solar_race_planner.ingest.previous_runs                  # past forecasts at the stations
python -m solar_race_planner.correct.ghi_bias                      # → data/models/ghi_bias.*
python -m solar_race_planner.correct.model_weights                 # → data/models/model_weights.json
python -m solar_race_planner.correct.nowcast --car <car.yaml>      # → data/models/nowcast.json
python -m solar_race_planner.evaluate.tree_shading --car <car.yaml>   # does roadside shading help?
```

### Load the database

```bash
docker compose up -d db                                # PostGIS on localhost:5432
alembic upgrade head                                   # tables (the API container also does this on start)
python -c "from solar_race_planner.storage.db import SessionLocal; \
from solar_race_planner.storage.parquet_io import import_route_from_parquet; \
print(import_route_from_parquet(SessionLocal(), 'data/route/segments.parquet'), 'segments')"
```

Then make the first plan. Start the API (next step), then:

```bash
curl -X POST localhost:8000/plan/run -H 'Content-Type: application/json' \
  -d '{"start_time": "2025-08-24T08:00:00+09:30", "start_soc": 1.0}'
curl localhost:8000/jobs/<job_id>          # until "status": "completed"
```

Until a plan exists, the pages say "No plan in the database yet."

### Start

There are three ways to run it.

**Two terminals**, with the venv active for the API:

```bash
uvicorn solar_race_planner.serve.app:app --reload --env-file .env   # API on http://localhost:8000 (docs at /docs)
cd frontend && npm run dev                          # web app on http://localhost:5173
```

In dev, the web app's `/api/*` is proxied to the API on port 8000. Set `API_URL` to use another
address.

The plan explainer (`POST /assistant`, try it at http://localhost:8000/docs) answers with Google Gemini when
`GEMINI_API_KEY` is set in `.env` (a free key from aistudio.google.com; see `.env.example`; `docker compose`
reads it too), and with canned answers to the demo
questions when it isn't. It answers from the latest stored plan and re-plans what-ifs with the planner.

**Everything at once** (API, web app, PostGIS):

```bash
docker compose up --build
```

**Without a backend**, on the in-browser stand-ins:

```bash
cd frontend && VITE_API_MOCK=true npm run dev
```

Build-time settings for the web app:
- `VITE_API_URL`: where the deployed API is.
- `VITE_API_MOCK=true`: use the stand-ins.
- `VITE_REPO_URL`: points the Contact links at a fork.

---

## API

Interactive docs are at `http://localhost:8000/docs`.

**Web app endpoints** (root):

| Method and path | What | Used by |
|---|---|---|
| `GET /health` | Status and version | Status pill, deploy smoke test |
| `GET /route` | Route as GeoJSON: simplified line, start, control stops, finish, and one feature per km with its road attributes | Overview, Map, Re-plan |
| `GET /route/segments?start_km=&end_km=` | Every 100 m segment in a window (at most 200 km) | Map detail |
| `GET /plan` | Latest plan: per-km time, speed and SoC on P10/P50/P90, stops, race days | Overview, Plan, Map, Re-plan |
| `GET /forecast` | Newest forecast at the latest plan's km and planned times: irradiance, headwind | Map, offline banner |
| `GET /layers/{landcover\|z0}` | Map layer: tile URLs, legend, credit | Map |
| `POST /plan/run` | Start a plan job; returns `202` and `status_url` | Scripts, operators |
| `GET /jobs/{id}` | Job status (`queued`, `running`, `completed`, `failed`) and result | Polling |
| `POST /replan` | Plan from the car's km, time and SoC to the finish, with the Car page's car | Re-plan |
| `POST /scenarios` | One to three what-if variants (start SoC, cloud timing, forecast band, drag, strategy) side by side | What-if |

**Raw data and files** (`/api/v1`):

| Method and path | What |
|---|---|
| `GET /api/v1/route?start_km=&end_km=` | Route segments as rows, with provenance |
| `GET /api/v1/forecast?km=&valid_time=` | Stored forecasts; the nearest one to a km and time |
| `GET /api/v1/plan/latest`, `GET /api/v1/plan/{id}` | Stored plans with their segments |
| `GET /api/v1/plan/{id\|latest}/export.csv`, `.../export.pdf` | A plan day by day in local race time, as CSV or a printable PDF |
| `POST /api/v1/telemetry` | Live telemetry (needs `Authorization: Bearer <TELEMETRY_TOKEN>`) |
| `GET /api/v1/telemetry/latest` | Newest telemetry reading |

The full request and response shapes are in [docs/data-contracts.md](docs/data-contracts.md).

---

## Web app

| Page | What it shows | Calls |
|---|---|---|
| **Overview** (`/`) | Finish time, the day-by-day plan and a sketch of the route | `/plan`, `/route` |
| **Plan** (`/plan`) | Stage-by-stage targets: speed, arrival time and battery at each stop. It keeps the phone screen on. | `/plan` |
| **Map** (`/map`) | Route on a map, with a timeline of speed, SoC, sunlight and wind along it. Land cover or z0 can be shown underneath. | `/route`, `/plan`, `/forecast`, `/layers/*` |
| **Re-plan** (`/replan`) | Enter (or locate) where the car is, the time and the battery level, and get a new plan to the finish | `/plan`, `/route`, `POST /replan` |
| **What-if** (`/what-if`) | Up to three scenarios side by side, B and C compared with A | `POST /scenarios` |
| **Car** (`/car`) | The car profile: mass, drag, tyres, array, battery. It is kept in this browser only and sent with each plan request. | none |

### On a phone

The web app installs to a phone's home screen and opens full screen like an app; there is
nothing to download. Open the deployed (HTTPS) address, then:

- **Android, Chrome:** menu ⋮ → **Add to Home screen** (or **Install app**).
- **iPhone, Safari:** **Share → Add to Home Screen**. The app shows this tip on iPhones.

"Use my location" on Re-plan and installing both need HTTPS. They work on the deployed address
and on `localhost`, not on a laptop's address over local Wi-Fi.

### Offline

Once it has been opened with signal, the app works without it. Its service worker
(`frontend/src/service-worker.js`) keeps the app, the last plan and forecast, and the map tiles
already seen. A banner shows when the app is offline and how old the forecast is. The service
worker exists only in builds:

```bash
cd frontend && npm run build && npx vite preview
```

---

## Repository layout

```
Solar-Race-Planner/
  src/solar_race_planner/
    ingest/      route, segments, speed limits, stops, elevation, roughness, tree cover, forecasts, stations, telemetry
    correct/     forecast bias model, model weights, live nowcast (AI)
    evaluate/    baselines, tree shading, shared error metrics
    model/       car profile, energy model, wind, race rules, simulator, planner, optimiser, demos
    storage/     database connection, ORM models, data access, Parquet import/export
    serve/       FastAPI app, routers, schemas, services (plan export), response views and cache, job runner
  migrations/    Alembic schema migrations (001 schema, 002 telemetry, 003 jobs)
  frontend/      React + Vite + TypeScript web app, Vitest tests
  tests/         Python tests, one folder per stage
  configs/       car.reference.yaml (placeholder car), race.bwsc.yaml (route, rules, stops)
  data/          local data (git-ignored, except the README)
  docs/          architecture, contracts, testing, deployment, model card
  .github/       CI, deploy and release workflows
  Dockerfile, docker-compose.yml, requirements.txt (pinned runtime), pyproject.toml
```

---

## Test, lint and release

Run these before opening a PR:

```bash
ruff check . && ruff format --check .   # lint; `ruff format .` fixes formatting
pytest                                  # Python tests (offline; `-m live` for the network ones)
cd frontend && npm test                 # frontend tests (they run on the stand-ins)
```

The API tests run against a temporary SQLite database, so they need neither Docker nor the network.

**Deploy.** Merging to `main` runs the tests and then builds and deploys the API and the web app
on Northflank ([docs/deployment.md](docs/deployment.md)).

**Release.** A release gives a version a number and notes on GitHub:

1. In a pull request, set the same new version in `pyproject.toml` and the frontend, then merge it:

   ```bash
   cd frontend && npm version 0.2.0 --no-git-tag-version   # package.json and its lock file
   ```

2. Tag the merged commit on `main` and push the tag:

   ```bash
   git switch main && git pull
   git tag v0.2.0 && git push origin v0.2.0
   ```

The Release workflow then:
- checks that the tag is on `main` and matches both versions;
- runs the tests;
- publishes the release with notes from the pull requests merged since the last one.

A tag such as `v0.2.0-rc.1` makes a pre-release. After changing the version, rerun
`pip install -e ".[dev,geo,model]"` so a local API reports it too.

---

## Known gaps

- **Plans need a forecast in the database.** `ingest.forecast_refresh` loads it into
  `weather_forecasts` (docker compose runs it in a loop) and then plans the race from the start line
  (at `SRP_RACE_START`, else the next 08:00 race morning), so `GET /plan` has a plan on the latest
  forecast. Until it has run there is no plan.
- **The route is loaded with a Python one-liner.** There is no CLI for
  `import_route_from_parquet` yet (see [Load the database](#load-the-database)).
- **The API still runs the cruise-speed planner.** The DP optimiser (`model/optimiser.py`) and
  the arrival-time ↔ forecast loop are not behind `/plan/run`, `/replan` or `/scenarios` yet.
- **The map layers come from Microsoft Planetary Computer.** The architecture names Earth
  Engine; Planetary Computer needs no key. Earth Engine or TiTiler can replace it without
  changing `/layers`.

---

## Documents

| File | What |
|---|---|
| [docs/architecture.md](docs/architecture.md) | Structure, stack, design principles, data flow |
| [docs/data-contracts.md](docs/data-contracts.md) | File formats and API shapes between stages |
| [docs/testing.md](docs/testing.md) | How each part is tested on its own |
| [docs/test-plan.md](docs/test-plan.md) | Locked test days and how models are scored |
| [docs/model-card.md](docs/model-card.md) | What each model predicts, what it is trained on, its error and its limits |
| [docs/deployment.md](docs/deployment.md) | Hosting on Northflank |
| [docs/bwsc-facts.md](docs/bwsc-facts.md) | The competition |
| [AGENTS.md](AGENTS.md) | Rules for AI coding assistants |

## Data and licences

| Data | Source | Licence |
|---|---|---|
| Route and base map | © OpenStreetMap contributors | ODbL |
| Map tiles | OpenFreeMap, © OpenMapTiles | free, no key |
| Weather forecasts | Open-Meteo | CC BY 4.0 |
| Land cover | © ESA WorldCover project / Copernicus Sentinel data | CC BY 4.0 |
| Land cover tiles | Microsoft Planetary Computer | free, no key |
| Ground-truth solar exposure | Australian Bureau of Meteorology | BoM's terms of use |
