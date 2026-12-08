# Demo Environment & Seed Data

Solar Race Planner ships with a deterministic, offline-ready demo dataset for the Darwin to Adelaide corridor (`configs/race.bwsc.yaml` + `configs/car.reference.yaml`). It requires no external network calls or data files and leaves the database in the exact same known state everywhere — hosted on Northflank or locally on a laptop with Wi-Fi off.

---

## 1. Local Docker Startup & Seeding

Ensure `.env` exists (copy from `.env.example` once):

```bash
cp .env.example .env
```

Start the stack and seed the database in one command:

```bash
docker compose up -d
docker compose run --rm seed
```

`seed` reuses the `api` image, runs `alembic upgrade head`, and idempotently populates:
- Darwin -> Adelaide route segments with snapped control stops, elevation/slope, heading, speed limits, and roughness `z0`
- A deterministic 7-day weather forecast issue (`P10`/`P50`/`P90` irradiance, temperature, wind)
- A multi-day baseline race plan with full provenance (`weather_issued_at`, `car.reference.yaml` hash, git SHA)
- Sample Day 1 telemetry readings so live re-plan flows work immediately

Running `docker compose run --rm seed` again is a safe no-op.

### Reset Back to Clean Demo State

To wipe route, forecast, plan, job, and telemetry tables and re-seed from scratch:

```bash
docker compose run --rm seed --reset
```

---

## 2. Hosted Environment (Northflank)

The same `api` container image runs the seed CLI against the managed Northflank PostgreSQL + PostGIS database.

Run as a one-off job (or in a service shell) with `SRP_DATABASE_URL` set in Northflank's environment/secrets:

```bash
python -m solar_race_planner.storage.seed
```

To reset the hosted demo database to the clean baseline:

```bash
python -m solar_race_planner.storage.seed --reset
```

---

## 3. Local Python / SQLite (No Docker)

You can also run the seeder directly against a local SQLite file or PostgreSQL instance:

```bash
python -m solar_race_planner.storage.seed --database-url sqlite:///demo.db
```

Pass `--no-migrate` if the schema is already at `head`, or `--reset` to rebuild the demo data.

---

## 4. Offline Laptop Checklist (Before Disabling Wi-Fi)

Complete these steps **while online** before heading to a venue or field test without internet:

1. **Pre-pull and build Docker images:**
   ```bash
   docker compose build
   docker compose pull db frontend
   ```
2. **Start the stack and seed the database:**
   ```bash
   docker compose up -d
   docker compose run --rm seed
   ```
3. **Verify API health and seeded endpoints:**
   - `curl http://localhost:8000/health`
   - `curl http://localhost:8000/api/v1/plan/latest`
   - `curl http://localhost:8000/api/v1/telemetry/latest`
4. **Pre-cache map tiles & PWA assets in the browser:**
   - Build or open the production frontend (`cd frontend && npm run build && npx vite preview`, or open the Docker frontend URL).
   - Pan and zoom along the Darwin -> Adelaide route corridor and open the Plan, What-If, and Re-plan views so the service worker (`frontend/src/service-worker.js`) caches the app shell, latest plan/forecast payloads, and visible map tiles.
5. **Test offline parity:**
   - Turn off Wi-Fi / disconnect the network.
   - Reload the web app and confirm the route, forecast, plan exports (CSV/PDF), and live re-plan still work end-to-end.
   - Run `docker compose run --rm seed --reset` to confirm a full reset works with zero network access.
