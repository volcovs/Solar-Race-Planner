# Background Jobs, Re-planning, and Scenario Comparison

This document describes the code changes needed to deliver asynchronous optimisation, job polling, live re-planning, and comparison of up to three strategy scenarios. It is an implementation guide only; it does not itself add the feature.

## Goal

Optimisation may take longer than an HTTP request should remain open. The API must therefore create a persistent job, return its identifier immediately, run the optimisation in the background, and let the UI poll for completion.

The same planning service must support:

- a new full-route plan;
- a re-plan beginning at the live vehicle state;
- up to three independently configured scenario variants returned in request order.

Completed job results must be stored in the database. A process restart may interrupt an in-flight task, but it must not erase jobs that already completed.

## Existing starting point

The current API already has:

- `POST /api/v1/plan/run`, currently returning `501 Not Implemented`;
- route, weather, and plan storage models;
- database session dependency `get_db()`;
- `PlanRunRequest`, `PlanSummaryOut`, and `PlanDetailOut` schemas.

The implementation should extend these components rather than maintain a second in-memory job registry.

## Data model changes

Create a new Alembic migration, for example `002_add_jobs_table.py`. Do not edit migration `001` after it could have run in another environment.

### `jobs` table

Add a durable job table with these fields:

| Field | Type | Purpose |
|---|---|---|
| `id` | UUID/string primary key | Public job identifier returned to the UI. |
| `kind` | string | `plan`, `replan`, or `scenario`. |
| `status` | string | `queued`, `running`, `completed`, or `failed`. |
| `created_at` | timezone-aware UTC datetime | When the job was accepted. |
| `started_at` | timezone-aware UTC datetime, nullable | When work actually began. |
| `completed_at` | timezone-aware UTC datetime, nullable | When it reached a terminal state. |
| `request` | JSON | Sanitised planning inputs for traceability. |
| `plan_id` | nullable foreign key/string | Generated plan, when applicable. |
| `result` | JSON, nullable | Pollable completed result. |
| `error` | text, nullable | Safe failure description. |

Add indexes for `status` and `created_at`. Keep timestamps timezone-aware, matching the existing storage contract.

### ORM and access layer

Add a `Job` model in `storage/models.py` and expose focused helper functions in `storage/access.py`:

- `create_job(session, kind, request)` inserts a `queued` job and commits it before background work begins.
- `mark_job_running(session, job_id)` sets `status`, `started_at`, and clears any stale error.
- `complete_job(session, job_id, result, plan_id=None)` writes the JSON result, associated plan ID, completion time, and `completed` state in one transaction.
- `fail_job(session, job_id, error)` writes a safe error message, completion time, and `failed` state.
- `get_job(session, job_id)` retrieves one job for polling.

These helpers must use a fresh session in the worker. A request-scoped SQLAlchemy session must not be passed into a background thread.

## API contracts

Mount the new routers under the existing `/api/v1` prefix so all endpoints share a consistent versioned API.

### Start a plan job

`POST /api/v1/plan/run`

1. Validate the existing plan inputs.
2. Create and commit a job row with `status="queued"`.
3. Schedule background execution.
4. Return HTTP `202 Accepted` immediately.

Suggested response:

```json
{
  "job_id": "job-uuid",
  "status": "queued",
  "created_at": "2026-12-01T10:00:00Z",
  "status_url": "/api/v1/jobs/job-uuid"
}
```

The request must not return a fake completed plan and must not wait for the optimiser.

### Poll a job

`GET /api/v1/jobs/{job_id}`

Return `404` when the ID is unknown. Otherwise return its durable state:

```json
{
  "job_id": "job-uuid",
  "status": "completed",
  "plan_id": "plan-uuid",
  "result": {"...": "completed plan payload"},
  "error": null
}
```

While the job is `queued` or `running`, `result` is `null`. When it is `failed`, `error` contains a safe message and no traceback or secret configuration.

### Re-plan from live state

`POST /api/v1/replan`

Accept a validated live state:

```json
{
  "km": 1500.0,
  "time_utc": "2026-12-01T10:00:00Z",
  "soc": 0.65
}
```

The planner begins at that distance, time, and battery state rather than at the route origin. It should return the same columnar plan result as a completed plan job. If re-planning can be slow in production, it should reuse the same job mechanism and return `202`; if it is deliberately synchronous, document and enforce a safe execution limit.

### Compare scenarios

`POST /api/v1/scenarios`

Accept one to three scenario objects. Validate the upper limit in the request schema so four or more variants receive HTTP `422` before work starts.

Each variant may override:

| Input | Meaning |
|---|---|
| `start_soc` | Initial state of charge, constrained to `0.0–1.0`. |
| `weather_shift_h` | Forecast timing shift in hours. |
| `weather` | Forecast risk band, normally `p10`, `p50`, or `p90`. |
| `cda_factor` | Multiplier applied to the vehicle drag area. |
| `strategy` | Planner mode, for example `planned` or `constant`. |

Return an ordered comparison:

```json
{
  "plans": [
    {"scenario_index": 0, "...": "baseline plan"},
    {"scenario_index": 1, "...": "second plan"}
  ]
}
```

Preserve request order even when variants run concurrently. Each plan should include its applied inputs/provenance, total time, safety flag, and the same series needed by the UI to compare speed and battery curves.

## Background execution design

For the first implementation, use `asyncio.create_task()` from the FastAPI handler and `asyncio.to_thread()` for synchronous, CPU-bound optimisation and SQLAlchemy work.

The worker lifecycle is:

1. Open a new database session.
2. Mark the job `running`.
3. Read required route/weather data and execute the planner.
4. Persist the generated `Plan` and `PlanSegment` records.
5. Serialize a JSON-safe result.
6. Mark the job `completed`, saving `plan_id` and `result`.
7. On any exception, log the detailed error server-side and mark the job `failed` with a safe message.

Avoid holding the HTTP request session after its response has been returned. Avoid storing job state in module globals; module memory disappears during a container restart.

For workloads that outgrow one web process, replace the in-process task launcher with a dedicated worker such as RQ/Celery. The database contract and polling endpoint can remain unchanged.

## Planner service boundary

Add a planner-facing service module, for example `model/planner.py`, with a small explicit interface such as:

```python
def plan_race(
    *,
    start_km,
    start_time,
    start_soc,
    weather_shift_h=0.0,
    cda_factor=1.0,
    weather_band="p50",
    strategy="planned",
) -> PlanResult: ...
```

This service should:

- validate inputs independently of HTTP;
- consume route and weather data through repository/access functions;
- apply the requested weather shift, risk band, and drag adjustment;
- calculate speed, arrival, and battery series;
- enforce route/race constraints consistently for full plans and replans;
- return a serializable domain result, not a FastAPI response object.

The routers should only validate requests, start work, call this service, and translate results to response schemas.

## Schema changes

Add Pydantic models for:

- `JobAcceptedOut` — job ID, queued/running status, timestamp, and status URL;
- `JobStatusOut` — durable state, result, plan ID, and safe error;
- `ReplanRequest` — live kilometre, UTC time, and state of charge;
- `ScenarioRequest` — constrained list of one to three variants;
- `ScenarioVariant` — start SoC, weather shift/band, CdA factor, and strategy;
- `PlanResponseOut` — a UI-ready plan result with aligned arrays and summary fields.

Use Pydantic validators for finite numeric values, supported enum-like values, and the one-to-three scenario count. Ensure all datetimes are parsed and emitted as UTC.

## Frontend polling contract

The UI flow should be:

1. Send `POST /api/v1/plan/run`.
2. Save `job_id` and poll `status_url` with bounded retry/backoff.
3. Display queued/running progress without assuming a completion time.
4. On `completed`, render the returned plan or fetch it by `plan_id`.
5. On `failed`, show the safe message and allow a retry.

The UI must not depend on a job remaining in process memory; it should be able to resume polling after a refresh.

## Tests required for done

Add focused tests that prove the feature instead of only testing response shapes:

- `POST /plan/run` returns `202` and a pollable job ID.
- Polling moves from `queued`/`running` to `completed` and exposes a persisted result.
- The generated plan is available through the existing plan endpoint after completion.
- Unknown job IDs return `404`.
- A planner exception produces `failed` with a safe error and no leaked traceback.
- A re-plan starts exactly at the supplied kilometre, UTC time, and SoC.
- Scenario responses preserve input order and contain up to three plans.
- Four scenarios are rejected with `422`.
- Variant inputs visibly affect the corresponding plan result.
- Restart-resilience is covered at the persistence level: completed jobs can be read from a new session/process.

Run the repository checks from `README.md` before proposing the feature:

```bash
ruff check . && ruff format --check .
pytest
cd frontend && npm test
```

## Completion checklist

- [ ] Jobs are stored in the database before background work starts.
- [ ] `POST /plan/run` returns `202` and a job ID without waiting for optimisation.
- [ ] `GET /jobs/{id}` exposes queued, running, completed, and failed states.
- [ ] Completed results and plan IDs survive an API restart.
- [ ] `POST /replan` plans from live state.
- [ ] `POST /scenarios` compares one to three variants side by side.
- [ ] API schemas, tests, and OpenAPI documentation describe the new contracts.
- [ ] In-flight job interruption on a restart is documented or recovered by a durable worker.
