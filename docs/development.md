# Development

How to install, run, build the data, train the models, test and release. For how the parts fit
together, see [architecture.md](architecture.md).

You need Python 3.12, Node 22 and, for the full stack, Docker.

## Install, once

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

## Build the data

This step needs the network. Outputs go to `data/`, which is git-ignored except the route files
the app starts from (`data/route/segments.parquet`, `forecast_points.parquet`).

```bash
python -m solar_race_planner.ingest.route             # route from OpenStreetMap → data/route/route.parquet
python -m solar_race_planner.ingest.segments          # 100 m segments, stops, speed limits, towns → data/route/segments.parquet, control_stops.parquet
python -m solar_race_planner.ingest.forecast_points   # forecast points → data/route/forecast_points.parquet
python -m solar_race_planner.ingest.forecast_contract validate data/forecasts/forecast_*.parquet   # check forecast files (exits 1 on an error)
python -m solar_race_planner.ingest.stations          # BoM solar stations → data/stations/ (daily files from BoM by hand, see data-contracts.md)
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

## Try the optimiser

This needs no data and no network, but does need the `dev` and `model` extras:

```bash
python -m solar_race_planner.model.demo.run_optimiser   # plans a made-up route next to constant speeds; prints and plots the plan
```

## Train and score the models (optional)

These need the `model` extra. `--car` is the car profile that drove the reference race. What
each model does and how well is in [model-card.md](model-card.md).

```bash
python -m solar_race_planner.evaluate.baselines --car <car.yaml>   # → data/evaluation/baselines.parquet
python -m solar_race_planner.ingest.previous_runs                  # past forecasts at the stations
python -m solar_race_planner.correct.ghi_bias                      # → data/models/ghi_bias.*
python -m solar_race_planner.correct.model_weights                 # → data/models/model_weights.json
python -m solar_race_planner.correct.nowcast --car <car.yaml>      # → data/models/nowcast.json
python -m solar_race_planner.evaluate.tree_shading --car <car.yaml>   # does roadside shading help?
```

## Load the database

```bash
docker compose up -d db                                # PostGIS on localhost:5432
alembic upgrade head                                   # tables (the API container also does this on start)
python -m solar_race_planner.ingest.forecast_refresh   # route (first time), live forecast, first plan
```

Plans need a route and a forecast in the database. The refresh loads `data/route/segments.parquet`
when the database has no route, fetches the forecast (about 10 minutes) into `weather_forecasts`
and plans the race from the start line (at `SRP_RACE_START`, else the next 08:00 race morning).
Until a plan exists, the pages say "No plan in the database yet."

## Start

There are three ways to run it.

**Two terminals**, with the venv active for the API:

```bash
uvicorn solar_race_planner.serve.app:app --reload --env-file .env   # API on http://localhost:8000 (docs at /docs)
cd frontend && npm run dev                          # web app on http://localhost:5173
```

In dev, the web app's `/api/*` is proxied to the API on port 8000. Set `API_URL` to use another
address.

**Everything at once** (API, web app, PostGIS and the forecast refresh loop):

```bash
docker compose up --build
```

**Without a backend**, on the in-browser stand-ins (`frontend/src/mocks/`):

```bash
cd frontend && VITE_API_MOCK=true npm run dev
```

Build-time settings for the web app:

- `VITE_API_URL`: where the deployed API is.
- `VITE_API_MOCK=true`: use the stand-ins.
- `VITE_REPO_URL`: points the Contact links at a fork.

### Plan explainer

The chat panel (`POST /assistant`, try it at http://localhost:8000/docs) answers with Google
Gemini when `GEMINI_API_KEY` is set in `.env` (a free key from aistudio.google.com; see
`.env.example`; `docker compose` reads it too), and with canned answers to the demo questions
when it isn't. It answers from the latest stored plan and re-plans what-ifs with the planner.

### Offline mode and phones

The service worker (`frontend/src/service-worker.js`) keeps the app, the last plan and forecast,
and the map tiles already seen. It exists only in builds:

```bash
cd frontend && npm run build && npx vite preview
```

"Use my location" on Re-plan and installing to a phone both need HTTPS. They work on the deployed
address and on `localhost`, not on a laptop's address over local Wi-Fi.

## Test and lint

Run these before opening a PR; CI runs the same:

```bash
ruff check . && ruff format --check .   # lint; `ruff format .` fixes formatting
pytest                                  # Python tests (offline; `-m live` for the network ones)
cd frontend && npm test                 # frontend tests (they run on the stand-ins)
```

The API tests run against a temporary SQLite database, so they need neither Docker nor the
network. The testing rules are in [testing.md](testing.md).

## Deploy and release

**Deploy.** Merging to `main` runs the tests and then builds and deploys the API and the web app
on Northflank ([deployment.md](deployment.md)).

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
