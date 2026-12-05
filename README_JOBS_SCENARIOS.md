# Background Optimization Jobs, Live Re-Plan & Scenarios Guide

This document explains how the asynchronous job runner, live re-planning, and side-by-side scenario comparison work, and shows step-by-step how to run and test them.

---

## 1. How It Works (Architecture & Flow)

### A. Background Optimization (`POST /plan/run` & `GET /jobs/{id}`)

Optimizing a 3,027 km race strategy can take seconds to minutes, so the API never blocks the HTTP request waiting for the optimizer:

```
Client                              FastAPI (api)                         PostgreSQL (db)
  |                                       |                                      |
  |--- POST /plan/run ------------------->|                                      |
  |                                       |--- INSERT Job (status="queued") ---->|
  |                                       |--- BackgroundTasks.add_task(...)     |
  |<-- 202 Accepted {job_id, status_url} -|                                      |
  |                                       |                                      |
  |                                       | [Worker thread: status="running"] --->|
  |                                       | [Load route/weather -> plan_race()]  |
  |                                       |--- INSERT Plan + PlanSegments ------>|
  |                                       |--- UPDATE Job (status="completed",   |
  |                                       |       plan_id, result=JSON) -------->|
  |                                       |                                      |
  |--- GET /jobs/{job_id} --------------->|                                      |
  |                                       |--- SELECT Job by id ---------------->|
  |<-- 200 OK {status, plan_id, result} --|                                      |
```

1. **`POST /plan/run`** ([`serve/routers/strategy.py`](src/solar_race_planner/serve/routers/strategy.py), worker in [`serve/job_runner.py`](src/solar_race_planner/serve/job_runner.py)):
   * Immediately inserts a row into the **`jobs`** table (`status="queued"`) via [`access.create_job()`](src/solar_race_planner/storage/access.py).
   * Schedules `run_plan_job` as a FastAPI background task. It is a plain function, so it runs in a worker thread after the response is sent, with its own database session, keeping the event loop responsive.
   * Returns **`202 Accepted`** immediately with `job_id` and `status_url` (`/jobs/{job_id}`).
2. **Database Persistence (`jobs` table)** ([`storage/models.py`](src/solar_race_planner/storage/models.py) & [`002_add_jobs_table.py`](migrations/versions/002_add_jobs_table.py)):
   * While running, the worker updates the job to `status="running"`.
   * When complete, it saves the generated `Plan` and `PlanSegment` rows into `plans` / `plan_segments`, and stores the full JSON `result` directly on the `jobs` row with `status="completed"`.
   * If an exception occurs, it records `status="failed"` and the `error` text.
   * **Why DB-backed?** If a free-tier container restarts after a job completes, `GET /jobs/{id}` still returns the completed result from Postgres instead of losing in-memory state. (A job interrupted mid-execution by a restart cannot finish; the next `GET /jobs/{id}` reports it as `failed` with "Interrupted by a server restart", so the UI can offer to run it again.)
3. **`GET /jobs/{job_id}`** ([`serve/routers/jobs.py`](src/solar_race_planner/serve/routers/jobs.py)):
   * Queries Postgres for `job_id` and returns `status`, `plan_id`, `error`, and `result` (`PlanResponseOut`). Returns `404` if unknown.

---

### B. Physics-Based Strategy Planner (`model/planner.py`)

[`planner.py`](src/solar_race_planner/model/planner.py) reuses the vehicle dynamics in [`model.py`](src/solar_race_planner/model/model.py) (`battery_energy_wh`, `solar_energy_wh`, `segment_time_s`), [`CarConfig`](src/solar_race_planner/model/car.py), and the BWSC race rules in [`configs/race.bwsc.yaml`](configs/race.bwsc.yaml):

* **Corridor & Weather Sources:** Uses `route_segments` and `weather_forecasts` from PostgreSQL when populated, or falls back to the BWSC corridor config (`3026.92 km`, 9 control stops) and clear-sky irradiance curve when the database is empty.
* **BWSC Rules Enforced:**
  * Driving window: `08:00–17:00` local time (`Australia/Darwin`).
  * Static charging windows: `06:15–08:00` and `17:00–19:15` (overnight battery sealing `19:15–06:15`).
  * Mandatory `30 min` control stops at all remaining stops ahead of `start_km`.
* **Speed Selection:**
  * `strategy="planned"`: Adjusts speed to headwind/grade and battery reserve above `min_soc`, bisecting cruise speed to finish as fast as possible without dropping below `min_soc`.
  * `strategy="constant"`: Holds a constant target speed across the route.
  * Computes P50, P10 (pessimistic), and P90 (optimistic) battery SoC curves and `safe_under_p10`.

---

### C. Live Re-Plan (`POST /replan`)

[`serve/routers/strategy.py`](src/solar_race_planner/serve/routers/strategy.py):
* Accepts live vehicle state: `km`, `time_utc`, `soc`, and optional `car` profile (matching `frontend/src/lib/api.ts`).
* Runs `plan_race(...)` starting from `(km, time_utc, soc)` to Adelaide, saves the new plan in Postgres, and returns the columnar `PlanResponseOut` (`km`, `time_utc`, `speed_kmh`, `soc`, `soc_p10`, `soc_p90`, `stops`, `days`).

---

### D. What-If Scenario Comparison (`POST /scenarios`)

[`serve/routers/strategy.py`](src/solar_race_planner/serve/routers/strategy.py):
* Accepts `scenarios` (validated to **1–3 variants**; 4+ returns `422 Unprocessable Entity`) and an optional `car` profile.
* Each variant can override:
  * `start_soc` (`0.0–1.0`)
  * `weather_shift_h` (cloud timing shift in hours, e.g. `-1.0` to `+1.0`)
  * `weather` (`"p10"`, `"p50"`, `"p90"`)
  * `cda_factor` (aerodynamic drag multiplier, e.g. `0.9–1.1`)
  * `strategy` (`"planned"` or `"constant"`)
* Loads the route and forecast once, plans each variant in turn (about 0.2 s each) and returns `{"plans": [...]}` in the order requested; each plan carries `scenario_index`, its applied `inputs` and its `provenance`.

---

## 2. Step-by-Step: What to Do & How to Test It

### Step 1: Ensure the Containers & Database Are Up to Date

From `Solar-Race-Planner/`:

```bash
cd /Users/ionut/Desktop/solar4sale/Solar-Race-Planner

# Rebuild API container and start PostGIS + API
docker compose up --build -d db api

# Apply Alembic migrations (creates tables including 002 jobs table)
docker compose exec api alembic upgrade head
```

Verify the `jobs` table exists in Postgres:
```bash
docker compose exec db psql -U srp -d srp -c "\d jobs"
```

---

### Step 2: Test Background Optimization & Polling (`POST /plan/run` → `GET /jobs/{id}`)

1. **Start an optimization job:**
   ```bash
   curl -i -X POST http://localhost:8000/plan/run \
     -H "Content-Type: application/json" \
     -d '{"start_km": 0.0, "start_time": "2025-08-24T00:00:00Z", "start_soc": 1.0}'
   ```
   You will receive **`202 Accepted`** with JSON like:
   ```json
   {
     "job_id": "<your-job-uuid>",
     "status": "queued",
     "created_at": "...",
     "status_url": "/jobs/<your-job-uuid>"
   }
   ```

2. **Poll the job status and result** (replace `<your-job-uuid>`):
   ```bash
   curl -s http://localhost:8000/jobs/<your-job-uuid> | python3 -m json.tool | head -n 30
   ```
   Once complete, `"status"` will be `"completed"` with `"plan_id"` and `"result"` (`km`, `time_utc`, `speed_kmh`, `soc`, `soc_p10`, `soc_p90`, `stops`, `days`).

3. **Verify persistence across restart:**
   Restart the API container and poll the same job ID again:
   ```bash
   docker compose restart api
   curl -s http://localhost:8000/jobs/<your-job-uuid> | head -c 300
   ```
   It still returns `"status": "completed"` and the saved result because it is stored in PostgreSQL.

4. **Check that `/api/v1/plan/latest` also sees the new plan:**
   ```bash
   curl -s http://localhost:8000/api/v1/plan/latest | head -c 300
   ```

---

### Step 3: Test Live Re-Plan (`POST /replan`)

Simulate the car mid-race at `km=1500.0` (around Alice Springs) with `65%` battery:

```bash
curl -s -X POST http://localhost:8000/replan \
  -H "Content-Type: application/json" \
  -d '{
    "km": 1500.0,
    "time_utc": "2025-08-25T02:00:00Z",
    "soc": 0.65
  }' | python3 -c "import sys, json; d=json.load(sys.stdin); print('start_km:', d['km'][0], 'end_km:', d['km'][-1], 'hours:', d['total_time_hours'], 'safe_p10:', d['safe_under_p10'])"
```

---

### Step 4: Test Side-by-Side Scenario Comparison (`POST /scenarios`)

Compare 3 variants (baseline P50, pessimistic P10 with +10% drag & 70% start SoC, and optimistic P90 constant speed with -10% drag):

```bash
curl -s -X POST http://localhost:8000/scenarios \
  -H "Content-Type: application/json" \
  -d '{
    "scenarios": [
      {"start_soc": 1.0, "weather_shift_h": 0.0, "weather": "p50", "cda_factor": 1.0, "strategy": "planned"},
      {"start_soc": 0.7, "weather_shift_h": -1.0, "weather": "p10", "cda_factor": 1.1, "strategy": "planned"},
      {"start_soc": 1.0, "weather_shift_h": 1.0, "weather": "p90", "cda_factor": 0.9, "strategy": "constant"}
    ]
  }' | python3 -c "import sys, json; plans=json.load(sys.stdin)['plans']; print([(round(p['total_time_hours'],2), p['safe_under_p10'], p['soc'][-1]) for p in plans])"
```

Confirm validation rejects > 3 scenarios (returns `422`):
```bash
curl -i -X POST http://localhost:8000/scenarios \
  -H "Content-Type: application/json" \
  -d '{"scenarios": [{}, {}, {}, {}]}'
```

---

### Step 5: Interactive Testing via Swagger UI

Open **[http://localhost:8000/docs](http://localhost:8000/docs)** in your browser to inspect schemas and execute `POST /plan/run`, `GET /jobs/{job_id}`, `POST /replan`, and `POST /scenarios` visually.

---

### Step 6: Run Automated Tests & Linting

```bash
cd /Users/ionut/Desktop/solar4sale/Solar-Race-Planner
source .venv/bin/activate

# Code style & lint
ruff format --check .
ruff check .

# Offline API, storage, model, and weather tests
pytest tests/serve/ tests/storage/ tests/model/ tests/ingest/test_open_meteo.py -v
```
