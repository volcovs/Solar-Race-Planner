# Backend Commit Guide

This guide explains the three commits that introduced the database-backed API:

1. `67743c63231a85e9bf85208899423d9e9056e373` — persistence foundation.
2. `dca5cec77ce3ccc9452f54474bbcebd70c8c8216` — HTTP API and response schemas.
3. `5b2fa6a1fc64e29b4d208ba5c5a07d76a8dff87a` — database integration and correctness fixes.

Read them in that order. Each commit depends on the layer below it.

## 1. `67743c6` — persistence foundation

This commit adds a SQLAlchemy/PostGIS storage layer, its first Alembic migration, and tests.

### Database configuration: `src/solar_race_planner/storage/db.py`

- `get_database_url()` reads `SRP_DATABASE_URL`. It also converts a standard `postgresql://` URL into SQLAlchemy's `postgresql+psycopg://` driver form.
- `create_db_engine()` builds the shared SQLAlchemy engine and enables `pool_pre_ping`, which checks a pooled connection before reusing it.
- `SessionLocal` is the configured session factory.
- `get_db()` is FastAPI's dependency: it opens a session, yields it to the endpoint, and always closes it afterwards.
- `ensure_postgis_extension()` runs `CREATE EXTENSION IF NOT EXISTS postgis` and then queries `PostGIS_Version()`.

### ORM models: `src/solar_race_planner/storage/models.py`

Each class maps a Python object to a database table.

- `RouteSegment` represents a route interval. Its `segment_index` is unique, while `km` is indexed for distance-range queries. The optional `geom` field stores a geographic point in WGS84.
- `WeatherForecast` stores one weather sample at one route location and valid time. It includes irradiance, wind, temperature, forecast percentiles, and source fields.
- `Plan` stores a generated strategy and metadata such as start state, completion status, forecast-safety flag, and provenance.
- `PlanSegment` stores the per-segment recommendation for a plan: speed, arrival time, battery state, solar generation, and motor draw. Its foreign key to `plans.id` deletes segments when their parent plan is deleted.
- `BacktestResult` stores historical-comparison outputs.
- `TelemetryReading` stores incoming position, speed, battery, and power measurements.

### Data-access functions: `src/solar_race_planner/storage/access.py`

- `insert_route_segments()` initially creates ORM objects from dictionaries, writes them in one transaction, and returns the number of records.
- `get_route_segments()` selects rows at or after `start_km`, optionally stops at `end_km`, and orders the result by kilometre.
- `insert_weather_forecasts()` persists forecast dictionaries.
- `get_forecast_at_km()` originally searched a ±1 km window, but did not reliably select the nearest location and time; commit `5b2fa6a` corrects this.
- `save_plan()` writes a plan, flushes it so it has an ID, adds its child segment rows, commits, refreshes, and returns the plan.
- `get_plan()` retrieves one plan by ID; `get_latest_plan()` sorts by creation time descending and returns the newest.
- `save_backtest_result()` and `save_telemetry_reading()` use the same add, commit, refresh pattern for their respective models.

### Parquet bridge: `src/solar_race_planner/storage/parquet_io.py`

- `export_route_to_parquet()` reads ordered route rows, converts model attributes into simple dictionaries, and writes a Parquet file. It returns zero when there is no route data.
- `import_route_from_parquet()` initially read a Parquet table and passed its rows directly to `insert_route_segments()`. Commit `5b2fa6a` adds schema translation because ingest output uses different field names.

### Migration: `migrations/versions/001_initial_schema.py`

`upgrade()` creates the six storage tables, their primary/foreign keys, defaults, and indexes. `downgrade()` removes them in dependency-safe reverse order.

The original migration created tables for route segments, forecasts, plans, plan segments, backtests, and telemetry. It did not fully match the ORM's geometry and timezone configuration; commit `5b2fa6a` corrects that mismatch.

## 2. `dca5cec` — HTTP API and schemas

This commit puts an API contract in front of the persistence/model layer. At this point the endpoints are intentionally skeletons: they validate and serialize data but do not query the database yet.

### Application setup: `src/solar_race_planner/serve/app.py`

- `FastAPI(...)` sets the API title, version, documentation endpoints, description, and OpenAPI tag groups.
- The `cors_origins` comprehension splits `SRP_CORS_ORIGINS`, trims spaces, and removes trailing slashes before installing CORS middleware.
- `health()` returns a small status/version payload for deployment checks.
- `include_router()` mounts the route, weather, and plan APIs below `/api/v1`.

### Response schemas: `src/solar_race_planner/serve/schemas/`

- `ProvenanceMetadata` holds reproducibility metadata: generation time, code version, source dataset, model name, weather issue time, and notes.
- `RouteSegmentOut` and `RouteResponse` define the route JSON shape.
- `WeatherPointOut` and `WeatherResponse` define the weather JSON shape.
- `PlanSegmentOut`, `PlanSummaryOut`, and `PlanDetailOut` define plan responses.
- `PlanRunRequest` validates planning inputs such as current kilometre, UTC start time, state of charge, and risk band.
- `ConfigDict(from_attributes=True)` tells Pydantic it may serialize SQLAlchemy attributes directly.

### Route endpoint: `src/solar_race_planner/serve/routers/route.py`

`get_route()` serves `GET /api/v1/route`. It validates route bounds with FastAPI `Query` declarations and initially returns an empty list plus provenance. The later fix replaces the placeholder with a database query.

### Weather endpoint: `src/solar_race_planner/serve/routers/weather.py`

`get_forecast()` serves `GET /api/v1/forecast`, accepts optional `km` and `valid_time` filters, and initially returns no forecast rows. Commit `5b2fa6a` connects it to storage.

### Plan endpoints: `src/solar_race_planner/serve/routers/plan.py`

- `get_latest_plan()` initially returns a fake latest-plan response.
- `get_plan_by_id()` initially accepts only the fake skeleton identifier.
- `run_plan()` initially returns a fake queued computation. Commit `5b2fa6a` replaces that with a clear `501 Not Implemented` response until an optimizer job exists.

## 3. `5b2fa6a` — database integration and correctness fixes

This commit replaces API placeholders with real storage calls and fixes the persistence contract.

### API endpoints now use the database

#### `routers/plan.py`

- `get_latest_plan(db)` receives a session through `Depends(get_db)`, reads the latest plan, returns HTTP 404 when none exists, then serializes the ORM model with `PlanDetailOut.model_validate()`.
- `get_plan_by_id(plan_id, db)` now queries the requested ID and returns HTTP 404 only when no matching plan exists.
- `run_plan(request, db)` raises HTTP 501 rather than claiming that a strategy job has started. This accurately represents the unimplemented optimizer.

#### `routers/route.py`

- `get_route(..., db)` now calls `access.get_route_segments(db, start_km, end_km)`.
- The response count comes from `len(segments)` and the response contains the actual rows rather than an empty placeholder list.

#### `routers/weather.py`

- `get_forecast(..., db)` calls `get_forecast_at_km()` when a kilometre is supplied.
- Without a kilometre, it calls `get_forecasts()` to return a bounded, ordered collection.
- The response count now reflects actual results.

### Safer route insertion: `storage/access.py`

- `_ROUTE_SEGMENT_DEFAULTS` centralizes optional route attributes so imports may omit fields that do not yet exist in the source file.
- `_as_utc()` makes a naive database timestamp UTC or converts an aware timestamp to UTC. This is needed because SQLite tests can discard timezone information.
- `insert_route_segments()` becomes an upsert keyed by `segment_index`:
  1. return `0` for empty input;
  2. normalize each row and apply defaults;
  3. preserve `geom` only when it is present;
  4. choose PostgreSQL or SQLite native `INSERT ... ON CONFLICT DO UPDATE` support;
  5. write rows in 500-row batches;
  6. use a generic select-and-update fallback for other dialects;
  7. commit once and return the input count.

### Deterministic forecast lookup: `storage/access.py`

`get_forecast_at_km()` no longer returns whichever matching row the database happens to produce first.

- It first loads rows within ±1 km.
- It returns `None` when no row is available.
- With `target_time`, it ranks candidates by: nearest kilometre, nearest valid time, then newest issue time.
- Without `target_time`, it ranks by: nearest kilometre, newest issue time, then earliest valid time.
- `get_forecasts()` is added to return forecasts ordered by kilometre and valid time, optionally filtering from a target time and limiting the result to 500 rows.

### Production database behaviour: `storage/db.py`

- `_is_production_env()` recognizes explicit production values and managed deployments that provide `PORT`.
- `get_database_url()` now fails fast if a production deployment lacks `SRP_DATABASE_URL`. Local development retains a local fallback and emits a warning.
- `ensure_postgis_extension()` now returns the PostGIS version string on success. It logs and re-raises failures instead of silently returning `False`.

### Timestamp and migration alignment

- Every persisted datetime in `storage/models.py` becomes `DateTime(timezone=True)`, preserving the UTC contract for forecasts, plans, and telemetry.
- The migration adds the missing `geom` column, matching the ORM.
- The migration changes persisted datetimes to timezone-aware columns.
- It adds indexes for forecast issue time, plan creation time, and telemetry kilometre.
- It changes the database default for a new plan from `completed` to `computing`.

### Ingest Parquet compatibility: `storage/parquet_io.py`

The commit adds an explicit mapping from the ingestion output schema to the database schema:

| Ingest field | Database field |
|---|---|
| `segment_id` | `segment_index` |
| `km_start` | `km` |
| `lat` | `latitude` |
| `lon` | `longitude` |
| `control_stop` | `is_control_stop` |
| `grade_pct` | `slope_pct` |

`km_end` is dropped because the database stores one representative kilometre per segment. Missing Pandas values are converted to Python `None`, so the database receives SQL `NULL` instead of `NaN`/`pd.NA`.

### Tests

The test changes prove the new behavior with an in-memory SQLite database:

- endpoints return stored route, weather, and plan data;
- empty plan lookups return 404;
- strategy execution returns 501 until implemented;
- repeated route imports update the existing segment instead of failing;
- ingestion-format Parquet files map correctly;
- forecast selection is deterministic;
- production requires a configured database URL;
- migration SQL includes geometry and timezone-aware columns;
- PostGIS setup errors are surfaced instead of hidden.

## Important migration note

Commit `5b2fa6a` edits the existing `001_initial_schema.py` migration rather than adding a new migration. This is suitable only before `001` has been applied anywhere. A deployed database that already ran the original migration would need a follow-up migration to add the geometry column, timestamp changes, indexes, and revised defaults.
