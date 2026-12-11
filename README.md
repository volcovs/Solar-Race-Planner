# Solar Race Planner

A **race strategy app for solar cars**. It tells the team **how fast to drive, kilometre by
kilometre**, so the car crosses the route as quickly as possible **without running out of
battery**, using only **free weather forecasts and open satellite and map data**. When the
weather or the car's state changes during the race, it **re-plans in seconds**.

The showcase is the **Bridgestone World Solar Challenge (BWSC)**: about 3,000 km from Darwin to
Adelaide through the outback. Nothing is tied to one team or car: the car is a profile you edit
in the app, and the race is a config file.

## What it does

- **Speed plan.** Optimises the speed along the whole route against the live weather forecast,
  the car's energy use and battery, and the race rules (control stops, overnight stops, charging
  windows).
- **Risk band.** Shows the battery on a cloudy, a typical and a sunny forecast (P10, P50, P90),
  and says whether the plan is still safe on the cloudy one.
- **Re-plan and what-if.** Re-plans from where the car is now, or compares up to three
  scenarios side by side (start battery, cloud timing, drag, strategy).
- **Map and timeline.** The route on a map with speed, battery, sunlight and wind along it.
- **Plan explainer.** A chat panel that answers questions about the current plan.
- **Works on a phone, offline.** Installs to the home screen and keeps the last plan, forecast
  and map tiles for when there is no signal.

## On a phone

The web app installs to a phone's home screen and opens full screen like an app; there is
nothing to download. Open the deployed (HTTPS) address, then:

- **Android, Chrome:** menu ⋮ → **Add to Home screen** (or **Install app**).
- **iPhone, Safari:** **Share → Add to Home Screen**.

## Quick start

You need Docker. Copy the settings, then start the API, the web app and the database:

```bash
cp .env.example .env
docker compose up --build
```

- Web app: http://localhost:5173
- API and its interactive docs: http://localhost:8000/docs

The first forecast refresh loads the route, fetches the forecast (about 10 minutes) and makes the
first plan; until then the pages say "No plan in the database yet."

For local development without Docker, building the data, training the models, tests and
releases, see [docs/development.md](docs/development.md).

## Documents

| File | What |
|---|---|
| [docs/development.md](docs/development.md) | Install, run, build the data, test, lint and release |
| [docs/architecture.md](docs/architecture.md) | How it works: stages, stack, data flow, repository layout |
| [docs/data-contracts.md](docs/data-contracts.md) | API endpoints and the file formats between stages |
| [docs/testing.md](docs/testing.md) | How each part is tested on its own |
| [docs/test-plan.md](docs/test-plan.md) | Locked test days and how models are scored |
| [docs/model-card.md](docs/model-card.md) | What each model predicts, its error and its limits |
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
