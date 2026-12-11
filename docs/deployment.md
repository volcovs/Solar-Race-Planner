# Deployment

The production demo is hosted on **Northflank** using student cloud credits.
The entire stack can also run completely offline on a laptop via `docker compose up`.

---

## 1. Architecture on Northflank

| Component | Northflank Service Type | Details |
|---|---|---|
| **Database** | PostgreSQL Addon | Managed PostgreSQL with PostGIS extension |
| **API** | Deployment Service | Python 3.12 + FastAPI container running `solar_race_planner.serve.app` |
| **Frontend** | Static Site / Web Service | React + Vite single page application |

---

## 2. Database Setup (Northflank Postgres + PostGIS)

1. **Addon Creation**:
   - In your Northflank project, create a **PostgreSQL** addon.
   - PostGIS is supported on Northflank PostgreSQL.

2. **Connecting API to Postgres (Environment Variables & Secrets)**:
   - In Northflank, go to the **`api` service** -> **Environment**.
   - Either link the PostgreSQL addon directly or add the environment variable:
     ```bash
     SRP_DATABASE_URL=${POSTGRES_URI}
     ```
     *(Or paste the connection string: `postgresql://<user>:<password>@<host>:<port>/<dbname>?sslmode=require` as a secret).*
   - **Important**: The database connection string contains credentials. **Never commit it to git or push it in code.** It must exist only in Northflank's Environment Variables / Secrets.

3. **Schema Migrations**:
   - When the `api` container boots, it automatically runs `alembic upgrade head`.
   - The initial migration (`001_initial_schema.py`) executes:
     ```sql
     CREATE EXTENSION IF NOT EXISTS postgis;
     ```
     and creates all required tables and spatial indexes.

---

## Memory

Give the `api` service and the forecast job **1 GB** of memory. The API idles at about 190 MB
(pandas, numpy), the map page's requests add about 80 MB, and each plan it makes (re-plan, what-if,
the chat panel's what-ifs) peaks about 200 MB higher: three what-if scenarios reach about 550 MB.
With less, Northflank kills the container (`OOMKilled`) on those pages.

---

## 3. GitHub Actions CI/CD (`.github/workflows/deploy.yml`)

When changes are merged into `main`:
1. **Test job**: Runs CI tests (`pytest`, `ruff check`, `npm test`).
2. **Build job**: Triggers Northflank build via Northflank API using `NORTHFLANK_API_TOKEN` and `NORTHFLANK_PROJECT_ID`.
3. **Smoke test**: Polls `${API_URL}/health` to verify the deployment is live and healthy.

---

## 4. Forecast refresh (WX-07)

`python -m solar_race_planner.ingest.forecast_refresh` fetches the forecast along the route (ECMWF IFS
with its ensemble's P10/P50/P90), validates it (WX-08), writes `data/forecasts/live/forecast_<issue>.parquet`,
stores it in `weather_forecasts` and only then moves `data/forecasts/live/latest.json`. A failed or
invalid fetch changes nothing, so the API keeps serving the last good forecast; `GET /forecast/status`
says how old it is. It needs `data/route/forecast_points.parquet` and `segments.parquet` (under
`SRP_DATA_DIR`) and the database (`SRP_DATABASE_URL`). Both route files are committed (`data/route/`) and
copied into the image at `/app/data/route/`. When the database has no route yet (a new deployment), it
loads `segments.parquet` into `route_segments` first, so one run fills an empty database: route, forecast,
plan.

After a new forecast (or when the database has a forecast but no plan) it plans the race from the start
line as a plan job, so `GET /plan` always shows a plan on the latest forecast: from `SRP_RACE_START`
(ISO 8601 with a zone, e.g. `2026-12-14T08:00+09:30`) if set, else the next 08:00 on the race clock.
`--no-plan` skips it.

**Laptop (offline race setup):** `docker compose up` starts the `forecast` service, which runs it with
`--loop`: shortly after every model run (ECMWF runs start at 00/06/12/18 UTC and are public about 8 h
later, so at 02/08/14/20 UTC), retrying every 30 min while there is no signal or no new run.

**Northflank (hosted demo):** create a **Cron Job** service from the same image as the `api` service, with:
- schedule `5 2,8,14,20 * * *` (UTC);
- command override `sh -c "alembic upgrade head && python -m solar_race_planner.ingest.forecast_refresh"`
  (one refresh; exits 1 if it failed);
- environment `SRP_DATABASE_URL=${POSTGRES_URI}` from the PostgreSQL addon, exactly as on the `api`
  service, and optionally `SRP_RACE_START`;
- no volume needed: the route comes with the image, and the stored forecast lives in the database
  (each run writes its parquet copy under `data/forecasts/live/`, which a cron container discards).

Run the job once by hand after creating it (or after resetting the database): it loads the route, the
forecast (about 3 minutes) and the first plan, after which the web app shows it.

**A past race (optional):** `python -m solar_race_planner.ingest.archived_forecast` loads the forecasts
for the reference race in `configs/race.bwsc.yaml` (BWSC 2025, start 24 Aug 2025) as they were issued a
day ahead (Open-Meteo Previous Runs), stores them as one issue and plans that race on them (about
20 s). `--start 2025-08-24T08:00+09:30` picks another start. The web app's header then offers the race
next to the current one; the live refresh never prunes it. The archive has no ensemble, so its
P10/P90 bands are derived from GHI. Run it once with the same environment as the cron job, e.g. as a
one-off job with the command `python -m solar_race_planner.ingest.archived_forecast`.


---

## 5. Plan explainer (AI-05): secrets

| Variable | Service | What |
|---|---|---|
| `GEMINI_API_KEY` | API | Google Gemini API key for the plan explainer (`POST /assistant`), from aistudio.google.com. The free tier is enough; Google may use free-tier content to improve its products. `SRP_ASSISTANT_MODEL` changes the model (default `gemini-3.8-flash`); `SRP_ASSISTANT_FALLBACK_MODEL` (default `gemini-3.5-flash-lite`) answers when it is busy. |

Set the key as a **secret runtime variable** on the API service in Northflank, never in the repo, an image
or a build argument. Without it, the explainer gives canned offline answers.

### Settings

| Variable | Service | What |
|---|---|---|
| `SRP_ASSISTANT_PER_MINUTE`, `SRP_ASSISTANT_PER_DAY` | API | Caps on model calls from the explainer, paid or on a free tier (default 10 per client address a minute, 300 a day for the API); beyond them the explainer answers from the canned templates. Counted in memory per process, so they reset on restart and each worker counts its own. |
