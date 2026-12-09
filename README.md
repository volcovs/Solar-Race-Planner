# Solar Race Planner

We're building a **race strategy app for solar cars**. It tells the team **how
fast to drive, kilometre by kilometre**, so the car crosses Australia as quickly
as possible **without running out of battery**, using only **free weather
forecasts and open satellite/map data**. When the weather changes during the
race, it **re-plans in seconds**.

The showcase is the **Bridgestone World Solar Challenge (BWSC)**: about 3,000 km
from Darwin to Adelaide through the outback, run since 1987. 

## Run it

You need Python 3.12, Node 22 and, for the full stack, Docker.

Install, once:

```bash
cp .env.example .env
python3.12 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev,geo]"           # geo: the data pipeline (route, rasters)
cd frontend && npm ci && cd ..
```

Build the data (network required; outputs go to `data/`, which is git-ignored):

```bash
python -m solar_race_planner.ingest.route      # race route from OpenStreetMap → data/route/route.parquet
python -m solar_race_planner.ingest.segments   # 100 m segments, control stops, speed limits, towns → data/route/segments.parquet, control_stops.parquet
python -m solar_race_planner.ingest.forecast_points   # points to forecast (every ~15 km + stops, towns, wind hazards) → data/route/forecast_points.parquet
python -m solar_race_planner.ingest.forecast_contract validate data/forecasts/forecast_*.parquet   # check forecast files against the contract (exits 1 on an error)
python -m solar_race_planner.ingest.stations   # BoM solar stations along the route → data/stations/ (daily files from BoM by hand, see docs/data-contracts.md)
python -m solar_race_planner.ingest.historical_forecasts  # forecasts as issued for the reference race → data/forecasts/historical/{evening_before,morning_of}/ (needs the forecast points, WX-02)
python -m solar_race_planner.ingest.forecast_refresh   # the live forecast → data/forecasts/live/ and the database; --loop: after every model run (docker compose runs it)
```

See the speed optimiser plan a whole race on a made-up route, next to constant speeds (no data or
network; needs the `dev` and `model` extras). The settings are at the top of the file:

```bash
python -m solar_race_planner.model.demo.run_optimiser   # prints the plan; plots time lost, battery left, lead, speed and SoC
```

Score the baseline forecasts on the reference race (needs the `model` extra and
`data/reference/telemetry.parquet`; `--car` is the car that drove it):

```bash
python -m solar_race_planner.evaluate.baselines --car <car.yaml>   # → data/evaluation/baselines.parquet
```

Train the daily GHI bias correction on the station data (needs the `model` extra):

```bash
python -m solar_race_planner.ingest.previous_runs   # past forecasts at the stations → data/forecasts/stations/
python -m solar_race_planner.correct.ghi_bias       # → data/models/ghi_bias.*, data/evaluation/ghi_bias*
python -m solar_race_planner.correct.model_weights  # per-lead weights for the weather models → data/models/model_weights.json
```

Tune the live nowcast blend on the reference race (needs the telemetry and the historical forecasts):

```bash
python -m solar_race_planner.correct.nowcast --car <car.yaml>   # → data/models/nowcast.json, data/evaluation/nowcast.parquet
```

Run (two terminals, with the venv active for the API):

```bash
uvicorn solar_race_planner.serve.app:app --reload --env-file .env   # API on http://localhost:8000 (docs at /docs)
cd frontend && npm run dev                          # web app on http://localhost:5173
```

**Once the API serves actual data, rebuild the project and run with `VITE_API_MOCK=false`.**

The plan explainer (`POST /assistant`, try it at http://localhost:8000/docs) answers with Google Gemini when
`GEMINI_API_KEY` is set in `.env` (a free key from aistudio.google.com; see `.env.example`; `docker compose`
reads it too), and with canned answers to the demo
questions when it isn't. It runs on sample data until the plan API exists.

`VITE_REPO_URL` (optional, at build time) points the web app's Contact links at a fork.

Test and lint (run before opening a PR):

```bash
ruff check . && ruff format --check .   # lint; `ruff format .` fixes formatting
pytest                                  # Python tests (offline)
cd frontend && npm test                 # frontend tests
```

Or everything at once (API, web app, PostGIS):

```bash
docker compose up --build
```

## On a phone

The web app installs to a phone's home screen and opens full screen like an app; there is
nothing to download. Open the deployed (HTTPS) address, then:

- Android, Chrome: menu ⋮ → **Add to Home screen** (or **Install app**).
- iPhone, Safari: **Share → Add to Home Screen**. The app shows this tip on iPhones.

"Use my location" on Re-plan and installing both need HTTPS: they work on the deployed
address and on `localhost`, not on a laptop's address over local Wi-Fi. The icons are drawn
from `frontend/public/icons/icon.svg`.

### Offline

Once opened with signal, the app works without it: its service worker
(`frontend/src/service-worker.js`) keeps the app, the last plan and forecast, and the map tiles
seen. A banner shows when it's offline and how old the forecast is. It exists only in builds:

```bash
cd frontend && npm run build && npx vite preview
```

## Release

Merging to `main` deploys (see `docs/deployment.md`). A release gives that version a
number and notes on GitHub:

1. In a pull request, set the same new version in `pyproject.toml` and the frontend, then merge it:

   ```bash
   cd frontend && npm version 0.2.0 --no-git-tag-version   # package.json and its lock file
   ```

2. Tag the merged commit on `main` and push the tag:

   ```bash
   git switch main && git pull
   git tag v0.2.0 && git push origin v0.2.0
   ```

The Release workflow checks that the tag is on `main` and matches both versions, runs the tests,
and publishes the release with notes from the pull requests merged since the last one. A tag
such as `v0.2.0-rc.1` makes a pre-release. After changing the version, rerun
`pip install -e ".[dev,geo]"` so a local API reports it too.

## Documents

| File | What |
|---|---|
| [README_STATUS.md](README_STATUS.md) | Current project status & integration guide |
| [README_JOBS_SCENARIOS.md](README_JOBS_SCENARIOS.md) | Background jobs, live re-plan & scenarios guide |
| [README_HOW_IT_WORKS.md](README_HOW_IT_WORKS.md) | How the project works end to end, how satellite data is used, self-check questions |
| [docs/architecture.md](docs/architecture.md) | Structure, stack, data flow |
| [docs/data-contracts.md](docs/data-contracts.md) | File formats between layers |
| [docs/testing.md](docs/testing.md) | How each part is tested on its own |
| [docs/test-plan.md](docs/test-plan.md) | Locked test days and how models are scored |
| [docs/model-card.md](docs/model-card.md) | What each model predicts, is trained on, its error and limits |
| [docs/deployment.md](docs/deployment.md) | Hosting on Northflank |
| [docs/bwsc-facts.md](docs/bwsc-facts.md) | The competition |

## Data and licences

| Data | Source | Licence |
|---|---|---|
| Route and base map | © OpenStreetMap contributors | ODbL |
| Map tiles | OpenFreeMap, © OpenMapTiles | free, no key |
| Weather forecasts | Open-Meteo | CC BY 4.0 |
| Land cover | © ESA WorldCover project / Copernicus Sentinel data | CC BY 4.0 |

