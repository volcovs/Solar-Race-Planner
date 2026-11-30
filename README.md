# Solar Race Planner

A race strategy app for solar cars. It says **how fast to drive, kilometre by kilometre**, to
finish as fast as possible **without running out of battery**, using only free weather forecasts
and open map and satellite data, and **re-plans in seconds** when the weather changes.
The showcase is the Bridgestone World Solar Challenge: about 3,000 km from Darwin to Adelaide.

## Run it

Needs Python 3.12, Node 22 and, for the full stack, Docker.

```bash
cp .env.example .env
python3.12 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev,geo,model]"                       # geo: data pipeline; model: pvlib, ML
cd frontend && npm ci && cd ..
```

```bash
uvicorn solar_race_planner.serve.app:app --reload   # API on http://localhost:8000 (docs at /docs)
cd frontend && npm run dev                          # web app on http://localhost:5173
docker compose up --build                           # or everything: API, web app, PostGIS
```

The web app uses mock data until the API serves real data; then build it with
`VITE_API_MOCK=false`. `VITE_REPO_URL` (optional, at build time) points its Contact links at a fork.

## Data

Needs the network; everything goes to `data/` (git-ignored). File formats are in
[docs/data-contracts.md](docs/data-contracts.md).

```bash
python -m solar_race_planner.ingest.route      # race route from OpenStreetMap
python -m solar_race_planner.ingest.segments   # 100 m segments, control stops, speed limits, towns
python -m solar_race_planner.ingest.stations   # BoM solar stations (daily files downloaded by hand)
python -m solar_race_planner.evaluate.baselines --car <car.yaml>   # baseline forecasts scored on the reference race
```

The baselines need `data/reference/telemetry.parquet`, and `--car` must be the car that drove it.

## Test

Run before opening a PR:

```bash
ruff check . && ruff format --check .   # `ruff format .` fixes formatting
pytest                                  # offline
cd frontend && npm test
```

## Phone and offline

Open the deployed HTTPS address and add it to the home screen (Android, Chrome: ⋮ → **Add to Home
screen**; iPhone, Safari: **Share → Add to Home Screen**). Installing and "Use my location" need
HTTPS or `localhost`.

Once opened online, the app works offline: its service worker keeps the app, the last plan and
forecast, and the map tiles seen. It exists only in builds:

```bash
cd frontend && npm run build && npx vite preview
```

## Release

Merging to `main` deploys ([docs/deployment.md](docs/deployment.md)). To release a version:

1. In a PR, set the same version in `pyproject.toml` and the frontend
   (`cd frontend && npm version 0.2.0 --no-git-tag-version`), then merge.
2. Tag `main` and push the tag:

   ```bash
   git switch main && git pull
   git tag v0.2.0 && git push origin v0.2.0
   ```

The Release workflow checks the tag against both versions, runs the tests and publishes notes
from the merged PRs. A tag like `v0.2.0-rc.1` makes a pre-release.

## Documents

| File | What |
|---|---|
| [docs/architecture.md](docs/architecture.md) | Structure, stack, data flow |
| [docs/data-contracts.md](docs/data-contracts.md) | File formats between layers |
| [docs/testing.md](docs/testing.md) | How each part is tested on its own |
| [docs/deployment.md](docs/deployment.md) | Hosting on Northflank |
| [docs/bwsc-facts.md](docs/bwsc-facts.md) | The competition |

## Data and licences

| Data | Source | Licence |
|---|---|---|
| Route and base map | © OpenStreetMap contributors | ODbL |
| Map tiles | OpenFreeMap, © OpenMapTiles | free, no key |
| Weather forecasts | Open-Meteo | CC BY 4.0 |
| Land cover | © ESA WorldCover project / Copernicus Sentinel data | CC BY 4.0 |
