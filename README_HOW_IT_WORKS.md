# How the Solar Race Planner works, from scratch

This guide explains the whole project from the beginning: the problem, every stage the data
goes through, the physics, the planner, the API and the web app. It then covers how satellite
data is used, and ends with questions to check your own understanding.

Each part says whether it is **working today** or **planned**. The design
([docs/architecture.md](docs/architecture.md)) goes further than the code does so far, and it is
easy to mix the two up.

---

## 1. The problem in one paragraph

A solar car crosses Australia, about 3,027 km from Darwin to Adelaide, in roughly four to six days.
Its only fuel is sunlight on a ~4 m² array, and its battery is small: 3.06 kWh (11 MJ), the size of
a few laptop batteries. Drive too fast and the battery runs flat, so the car crawls. Drive too slowly
and it loses time it never gets back. The planner's job is to answer **"how fast should we drive
at each kilometre so we finish soonest without the battery dropping below a safety floor?"** It
answers before the race and again during it, whenever the weather or the car's state changes.

To do that it needs to know:

| Question | Where the answer comes from |
|---|---|
| Where does the road go, and which way does it face? | OpenStreetMap (route geometry) |
| Is the road going up or down? | Satellite elevation model (Copernicus DEM), *planned* |
| How much does wind slow down near the ground here? | Satellite land cover (ESA WorldCover) → roughness, *planned in the model; on the map today* |
| How much sun and wind will there be, and when? | Weather forecasts (Open-Meteo) |
| How does this car turn energy into speed? | The car profile (`configs/car.reference.yaml`) |
| What does the race allow? | The race rules (`configs/race.bwsc.yaml`) |

---

## 2. The big picture

The project is a **modular monolith with a batch pipeline**: one Python package, made of stages
that pass files or database rows to each other.

```mermaid
flowchart LR
  I["1 · Ingest<br/>OSM · satellites · Open-Meteo"] --> P["2 · Process<br/>segments · physics · planner"]
  P --> S["3 · Store<br/>PostgreSQL + PostGIS"]
  S --> V["4 · Serve<br/>FastAPI"]
  V --> F["5 · Web app<br/>React + MapLibre"]
```

| Stage | Code | What it does |
|---|---|---|
| Ingest | `src/solar_race_planner/ingest/` | Downloads the route, cuts it into segments, places control stops, fetches forecasts |
| Process | `src/solar_race_planner/model/` | Energy physics (`model.py`), car profile (`car.py`), race planner (`planner.py`) |
| Store | `src/solar_race_planner/storage/` | Tables (`models.py`), queries (`access.py`), Parquet import/export (`parquet_io.py`), migrations in `migrations/` |
| Serve | `src/solar_race_planner/serve/` | The HTTP API: routers, schemas, background job runner |
| Web app | `frontend/` | The pages a strategist uses in the support car |

**Design rules that explain many choices:**

1. **Files between stages.** Each stage reads and writes a documented file format
   ([docs/data-contracts.md](docs/data-contracts.md)), so one broken stage doesn't break the others.
2. **Works offline.** The outback has almost no mobile signal. The same containers can run on a
   laptop in the support car, and internet is only needed to refresh forecasts.
3. **Traceable.** Every plan records where its inputs came from (`provenance`): route source,
   forecast issue time, car-profile hash, model name.
4. **Generic.** All car numbers live in one profile file; nothing is written for one specific team.

---

## 3. Step by step, from scratch

### Step 1: The rules and the car (configuration)

Nothing is hard-coded. Two YAML files describe the world:

- **`configs/race.bwsc.yaml`**: driving window 08:00–17:00, 30-minute control stops, static
  charging windows (06:15–08:00 and 17:00–19:15), the 9 control stops with their km, and the start
  and finish.
- **`configs/car.reference.yaml`**: a *placeholder* mid-field car with mass 260 kg, drag area CdA
  0.10 m², rolling resistance 0.006, a 4 m² array at 24% efficiency and a 3,060 Wh battery that
  must stay above 10%. Teams enter their own numbers on the web app's Car page, and the app sends
  them with each request.

### Step 2: The route (working)

```
OpenStreetMap ──► route.parquet ──► segments.parquet + control_stops.parquet ──► route_segments table
   (ingest/route.py)          (ingest/segments.py, control_stops.py)       (storage/parquet_io.py)
```

1. **`python -m solar_race_planner.ingest.route`** asks OpenStreetMap's Overpass API for the
   race highways (Stuart Highway A1/A87, then Highway 1). It finds the shortest path between
   consecutive waypoints (start → control stops → finish) and joins the pieces into one line.
   Lengths are **geodesic** (measured on the Earth's ellipsoid), not on a flat map.
2. **`python -m solar_race_planner.ingest.segments`** cuts that line into **100 m segments**,
   about 30,000 of them. Each segment has a km, a midpoint, and a **heading**: the compass direction
   the car drives. The heading matters because wind only hurts or helps along that direction.
3. **Control stops** are snapped onto the route. The official km from the race notes differ from
   the OSM route's km by a few km, so the code converts between the two.
4. `import_route_from_parquet()` loads the segments into the `route_segments` table. *No command
   runs it yet. It is a function you call.*

### Step 3: The weather (fetching works; loading into the database is not built yet)

`ingest/open_meteo.py` asks the free **Open-Meteo** API for forecasts at points along the route:
irradiance (global, direct and diffuse), wind speed, direction and gusts, temperature and cloud
cover. It retries, caches the raw answers in `data/forecasts/raw/` and writes
`forecast.parquet`.

From a forecast the planner needs three things:

- **Irradiance (GHI, W/m²)** in three bands: **P10** (pessimistic: 90% chance of more sun),
  **P50** (median) and **P90** (optimistic).
- **Headwind** = `wind_speed × cos(wind_direction − car_heading)`. The wind direction is where the
  wind comes *from*, so wind from straight ahead gives cos(0) = 1, a full headwind. Positive values
  slow the car; negative values are a tailwind.
- **Temperature**: hot solar cells lose about 0.29% of their output per °C above 25 °C.

### Step 4: The physics (working, `model/model.py`)

Driving at speed *v*, the car pushes against three forces:

| Force | Formula | Reference car at 80 km/h (22.2 m/s) |
|---|---|---|
| Air drag | ½ · ρ · CdA · (v + headwind)² | ½ · 1.18 · 0.10 · 22.2² ≈ **29 N → 650 W** |
| Rolling resistance | Crr · m · g | 0.006 · 260 · 9.81 ≈ **15 N → 340 W** |
| Climbing | m · g · sin(atan(grade)) | on a 2% climb: ≈ **51 N → 1,130 W** |

Power = force × speed. The battery also pays for drivetrain and discharge losses, so it delivers
a little more than the wheels use. Going downhill, the slope force turns negative and some energy
comes back through the motor.

The sun pays some of it back:
`solar power = GHI × array area × efficiency × temperature factor`. At 1,000 W/m² the reference
car makes 1,000 × 4 × 0.24 ≈ **960 W**, about what it needs to cruise on the flat at 80 km/h.
That balance is the whole game.

Each segment's battery change is **energy used − solar gained**.

### Step 5: The planner (working, `model/planner.py`)

The planner turns physics, weather and rules into a speed plan:

1. **Cut the route into ~1 km steps**, starting at the car's current km.
2. **Simulate the race** with a candidate *cruise speed*. At each step:
   - speed = cruise × (1 − 0.03 × headwind), easing off into headwinds, capped by the car's top
     speed and the road's speed limit;
   - move the clock, take energy out of the battery and put solar in, in all three bands at once;
   - at a control stop, park 30 minutes and charge from the array;
   - after 17:00, stop for the night. The car charges only in the evening and morning charging
     windows (the battery is sealed overnight) and starts again at 08:00.
3. **Find the fastest safe cruise speed by bisection.** Try a speed halfway between "safe" and
   "too fast", keep whichever half still has the answer, and repeat 12 times. "Safe" means the
   battery never goes below `min_soc` in the band the plan is made for.
4. **Report** the speed, time and SoC at every km, the P10/P90 SoC on the same schedule,
   `safe_under_p10` (whether the battery survives even pessimistic weather), total hours and the
   finish ETA.

Two strategies: **`planned`** (the method above) and **`constant`**, which holds the planned average
speed everywhere to show what ignoring the wind costs.

**Fallbacks:** if the database has no route, the planner uses the race config's corridor: flat,
with straight lines between known places. If it has no forecast, it assumes clear sky with fixed
P10/P50/P90 fractions. Either way it says so in `provenance.notes`, so the plan is never mistaken
for one made on real data.

**Planned upgrade:** the architecture calls for a **dynamic-programming (DP) optimiser over
km × battery state** in place of the single cruise speed. It would choose each segment's speed on
its own, re-run until the arrival times and the weather they meet agree, and apply an AI
correction to the forecasts.

### Step 6: Background jobs, re-plan, scenarios (working)

| Endpoint | What it does |
|---|---|
| `POST /plan/run` | Stores a job (`queued`), returns **202** with `job_id` at once, then plans in a background thread and saves the plan |
| `GET /jobs/{id}` | `queued` → `running` → `completed` (with `result`, `plan_id`) or `failed` (with a short error) |
| `POST /replan` | Plans from the car's live km, time and SoC to the finish; not stored, so the original plan stays there to compare with |
| `POST /scenarios` | 1–3 what-ifs (start SoC, cloud timing ±h, P10/P50/P90, drag ×, strategy), returned side by side in order |
| `GET /api/v1/plan/latest`, `/api/v1/plan/{id}` | Stored plans |
| `GET /api/v1/route`, `/api/v1/forecast` | Stored route segments and forecasts |

Jobs live in the database, not in memory, because a free-tier container can restart at any time. A
finished job survives a restart. A job that was running when the restart hit reports `failed`
("Interrupted by a server restart") the next time anyone asks.

### Step 7: Storage (working)

PostgreSQL with **PostGIS**, its geographic extension, holds `route_segments`,
`weather_forecasts`, `plans` and `plan_segments`, `jobs`, `backtest_results` and
`telemetry_readings`. Alembic migrations in `migrations/versions/` create them. All times are UTC,
and all distances are km from the Darwin start line.

### Step 8: The web app (working, with mock data by default)

React + MapLibre pages: **Race overview**, **Race plan**, **Route map**, **What-if scenarios**,
**Re-plan from here**, and **Car profile**. Until the API serves everything, the app uses a
built-in stand-in (`frontend/src/mocks/`). Build with `VITE_API_MOCK=false` to call the real API.
The app installs on a phone and keeps working offline once loaded.

---

## 4. How satellite data is used

Satellites see the whole 3,000 km corridor in the same consistent way, for free. That is something
no road survey can do. The project uses them for **what the ground is like**: its height and what
covers it. The weather comes from forecasts.

### The sources

| Source | What the satellite measures | Resolution | What we get from it | Status |
|---|---|---|---|---|
| **Copernicus DEM** | Ground height, from radar measurements by the TanDEM-X satellites | 30 m | `elevation_m` → `slope_pct` (grade) per segment | *Planned*: the columns exist and default to 0 |
| **ESA WorldCover 2021** | Land-cover class (trees, shrubs, grass, bare, built-up, water…), classified from Sentinel-1 radar and Sentinel-2 optical images | 10 m | `roughness_z0` per segment, and the map's land-cover layer | **Map layer working**; feeding z0 to the model is *planned* |
| **Sentinel-2 L2A** | Surface reflectance in visible and infrared bands | 10 m | **NDVI**, a greenness measure for the race month, to adjust vegetation and roughness for the season | *Planned* |
| **DEA Land Cover** (Digital Earth Australia) | Land cover from Landsat | 30 m | An independent cross-check of WorldCover | *Planned* (optional) |

The raster files stay where they are hosted (STAC catalogues such as Earth Search, Copernicus Data
Space and Microsoft Planetary Computer, or Google Earth Engine). The pipeline **samples them only
along the route corridor** and stores the per-segment numbers, so nobody downloads continents of
pixels. The `gee` extra in `pyproject.toml` is for this work.

### Use 1: Elevation → grade → climbing energy (planned)

```
DEM pixel heights ──sample at each 100 m segment──► elevation_m ──difference / 100 m──► slope_pct ──► climbing force
```

Grade enters the physics as `m · g · sin(atan(grade))`. Section 3 showed that a 2% climb at 80 km/h
costs the reference car **more power than drag and rolling combined**. Without a DEM, the planner
treats Australia as flat. Climbs and descents largely cancel out over the whole route, but they do
not cancel *in time*. A climb in the late afternoon, with a low battery and a weak sun, is where a
flat-earth plan goes wrong.

Two practical details: the DEM gives the height of the **surface** (it can include trees or
buildings), and 30 m noise turns into noisy grades. Expect smoothing along the route before
computing slope.

### Use 2: Land cover → roughness z0 → wind at the car (map working, model planned)

Weather forecasts give wind **at 10 m above the ground**. A solar car is about 1 m tall, where the
wind is weaker. How much weaker depends on how rough the surface is, which is described by the
**roughness length z0**. WorldCover's class becomes z0 through a lookup table
(`frontend/src/mocks/layers.ts`, values from Wieringa 1993 / WMO-No. 8, *provisional*). The
neutral **log wind profile** then scales the wind down:

```
wind(1 m) = wind(10 m) × ln(1 / z0) / ln(10 / z0)
```

| Land cover | z0 (m) | Share of the 10 m wind the car feels | An 8 m/s forecast becomes |
|---|---|---|---|
| Bare / sparse | 0.005 | 0.70 | 5.6 m/s |
| Grassland | 0.03 | 0.60 | 4.8 m/s |
| Shrubland | 0.1 | 0.50 | 4.0 m/s |

Drag grows with the **square** of the air speed, so this matters. Using the 10 m wind directly would
overstate headwind losses on most of the route. (Over trees or towns, z0 approaches the car's own
height and the simple formula stops holding there. Treat those segments with care.)

**On the map today:** the Route map shows real WorldCover 10 m tiles and a z0 colouring derived
from them, served by Microsoft Planetary Computer through a stand-in for the planned
`GET /layers/{name}` endpoint.

### Use 3: Sentinel-2 NDVI → seasonal vegetation (planned)

WorldCover is one snapshot from 2021. Outback vegetation changes with the season and with rain.
NDVI, computed from Sentinel-2's red and near-infrared bands as `(NIR − Red) / (NIR + Red)`,
shows how green the corridor is **in the race month**, so roughness can be adjusted for the actual
conditions. Optical satellites can't see through cloud, so a usable picture is a cloud-masked
composite of several passes.

### Satellites and the forecasts (indirect)

The project does not process satellite weather images itself. The weather models behind Open-Meteo
take in satellite observations among many others, so the forecasts carry that information
indirectly. The planned AI correction would compare forecasts with ground weather stations, not
with satellite images.

### Status summary

| Piece | Status |
|---|---|
| Route from OpenStreetMap, 100 m segments, headings, control stops | ✅ Working |
| Open-Meteo forecasts to Parquet | ✅ Working (no loader into the database yet) |
| Physics, planner, background jobs, re-plan, scenarios | ✅ Working |
| WorldCover land-cover and z0 map layers in the web app | ✅ Working (fetched in the browser; backend `/layers` planned) |
| DEM → elevation and grade | ⏳ Planned: `elevation_m` and `slope_pct` default to 0 |
| WorldCover → `roughness_z0` per segment → wind at car height | ⏳ Planned: column defaults to 0.03; the planner does not use it yet |
| Sentinel-2 NDVI, DEA cross-check | ⏳ Planned |
| DP optimiser, AI forecast correction, back-tests, telemetry | ⏳ Planned |

---

## 5. Run it from scratch

See [README.md](README.md) for the full commands. In short:

```bash
cp .env.example .env
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,geo]"
cd frontend && npm ci && cd ..

python -m solar_race_planner.ingest.route      # OSM → data/route/route.parquet
python -m solar_race_planner.ingest.segments   # → segments.parquet, control_stops.parquet

docker compose up --build                      # PostGIS + API + web app
# or: uvicorn solar_race_planner.serve.app:app --reload   and   cd frontend && npm run dev
```

Then try a background plan:

```bash
curl -s -X POST localhost:8000/plan/run -H 'Content-Type: application/json' \
     -d '{"start_time": "2025-08-23T22:30:00Z"}'            # → {"job_id": ..., "status_url": ...}
curl -s localhost:8000/jobs/<job_id>                         # poll until "completed"
```

API docs: <http://localhost:8000/docs>. Checks before a PR:
`ruff check . && ruff format --check . && pytest && (cd frontend && npm test)`.

---

## 6. Questions to answer yourself

Try each one without looking first, then check the file in brackets. Answers are in section 7.

### The problem and the rules

1. Why can't the car simply drive at its top speed all day? Answer in one sentence using the
   battery size and the array power. (`configs/car.reference.yaml`)
2. What happens to a plan if the car reaches 17:00 between two control stops? Where does it charge
   that evening, and until when? (`configs/race.bwsc.yaml`, `docs/bwsc-facts.md`)
3. Why does the planner keep a `min_soc` floor instead of planning to finish at 0%?

### Route and data

4. Why are route lengths measured geodesically instead of on a projected map? About how big would
   the error be over 3,000 km? (`ingest/segments.py`)
5. Why does each segment store a `heading_deg`, and which calculation would break without it?
6. The official control-stop km and the route's km differ by a few km. Why, and which one does the
   model use? (`ingest/control_stops.py`)
7. What is the difference between P10, P50 and P90 irradiance? Which one should a cautious team plan
   on, and what does it cost them?

### Physics

8. Which of the three forces grows fastest with speed, and why does that make easing off into a
   headwind worthwhile?
9. Work out the power the reference car needs at 60 km/h on the flat with no wind. Can the array
   alone supply it at 800 W/m²?
10. Wind blows *from* 200° and the car heads 180°. Is it a headwind or a tailwind, and how much of
    the wind speed counts?
11. Why does the battery lose more than the wheels use when driving, but gain *less* than the
    array makes when charging? (`model/model.py`)

### Planner

12. Why does bisection on cruise speed work here? What property of the problem does it rely on,
    and when could that property break?
13. A plan is `feasible: true` but `safe_under_p10: false`. What does that mean for the team on
    race day?
14. Why does the `constant` strategy finish no faster than `planned` and often go below the floor,
    even though it holds the same average speed?
15. What would a DP optimiser over km × SoC find that a single cruise speed cannot?
16. Why does `weather_shift_h` move the clouds but not the sun? (`Weather.at` in `model/planner.py`)

### Satellite data

17. What does each satellite source (Copernicus DEM, WorldCover, Sentinel-2, DEA) contribute, and
    which segment column does it fill?
18. Use the log wind profile to work out the wind at 1 m over grassland (z0 = 0.03 m) for a 10 m
    forecast of 10 m/s. By what factor does that change the drag from that wind?
19. Why is the log profile unreliable over trees and towns at the car's height?
20. Why sample rasters along the corridor instead of downloading them? What does the pipeline store,
    and what does it leave in the cloud?
21. Why might a DEM show a "climb" where the road is actually flat, and what processing would you add?
22. Why add Sentinel-2 NDVI if WorldCover already gives land cover? Why do you need a *composite*
    of several images rather than one?
23. Today `slope_pct` is 0 everywhere. Which plans would change most once real grades arrive, and in
    which direction?

### Jobs and architecture

24. Why are jobs stored in the database rather than a Python dictionary? What happens to a running
    job when the container restarts? (`serve/job_runner.py`, `storage/access.py`)
25. Why does the background job open its own database session instead of reusing the request's?
26. Why are `/replan` and `/scenarios` answered directly while `/plan/run` is a background job?
    When should that change?
27. Which "files between stages" rule would you follow to add a new data source without breaking
    the others? (`docs/data-contracts.md`)
28. A plan's `provenance.notes` says it used the flat corridor and clear sky. Which ingest steps
    would you run so the next plan uses real data?

---

## 7. Answers

Try the questions first. Each group is folded: click it to open. Hand calculations use the
reference car (260 kg, CdA 0.10 m², Crr 0.006, 4 m² array at 24%, 3,060 Wh battery, 10% floor).

<details>
<summary><b>The problem and the rules (1–3)</b></summary>

**1. Why not drive at top speed all day?** At 110 km/h the car needs about 2.3 kW from the battery.
The array makes at most about 0.96 kW. The usable battery is about 2.75 kWh, so a drain of about
1.4 kW empties it in roughly 2 hours. After that the car can only go as fast as the sun allows.

**2. Reaching 17:00 between stops.** The car stops for the night wherever it is, beside the road.
It charges from its array from the stop until 19:15 or sunset. The battery is sealed overnight. It
charges again from 06:15 to 08:00 and restarts at 08:00 from the marked spot. Finishing up to
10 minutes after 17:00 costs a time penalty. The planner lets a step run a minute or two past 17:00
and ignores that penalty.

**3. Why keep a `min_soc` floor?**

- Forecasts and the car model are never exact, so the floor is the margin for being wrong.
- A battery near empty sags in voltage, can't deliver full power, and deep discharge damages
  lithium cells.
- A battery at 0% means the car stops on the highway, which costs far more time than driving a
  little slower.

</details>

<details>
<summary><b>Route and data (4–7)</b></summary>

**4. Why geodesic lengths?** Flat map projections stretch distances, by up to about 0.4% over a
3,000 km north–south route. That is about 12 km. Measuring on the ellipsoid keeps the segment km,
the route length and the stop positions consistent with each other. Otherwise weather, stops and
segments would drift apart along the route.

**5. Why store `heading_deg`?** The headwind is `wind_speed × cos(wind_dir − heading)`. Without the
heading the model can't tell headwind from tailwind, and the drag calculation breaks. Wind only
matters along the direction the car drives.

**6. Why do official and route km differ?** The official km come from the organisers' route notes.
Our km come from the OpenStreetMap road line: different road centrelines, detours into stops, and a
different way of measuring. The model uses route km. Stops with coordinates are snapped onto the
line, and the others are interpolated between known points.

**7. P10, P50 and P90.**

- **P10:** a 90% chance the real irradiance is at least this much (pessimistic).
- **P50:** the median.
- **P90:** only a 10% chance of more (optimistic).

A cautious team plans on P10, or plans on P50 and checks `safe_under_p10`. The cost is time. In test
runs, planning on P10 took about 144 h against 125 h for P50, nearly an extra day. Those runs used
the clear-sky fallback, whose band fractions are assumed, so treat the gap as illustrative.

</details>

<details>
<summary><b>Physics (8–11)</b></summary>

**8. Which force grows fastest with speed?** Air drag: the force grows with the square of air speed,
so the power grows with roughly the cube. In a headwind each km costs much more energy, and in a
tailwind much less. Slowing down where a km is expensive and speeding up where it is cheap gives
about the same total time for less energy.

**9. Power at 60 km/h (16.7 m/s), flat, no wind.**

- Drag: 0.5 × 1.18 × 0.10 × 16.7² ≈ 16.4 N.
- Rolling: 0.006 × 260 × 9.81 ≈ 15.3 N.
- Total: 31.7 N × 16.7 m/s ≈ 528 W at the wheels, or ≈ 573 W from the battery after the
  0.95 × 0.97 losses.
- Array at 800 W/m²: 800 × 4 × 0.24 = 768 W, or about 723 W at a cell temperature of 45 °C.

So yes, the array alone covers it, with about 150–200 W spare.

**10. Wind from 200°, car heading 180°.** It is a headwind: cos(20°) ≈ 0.94, so 94% of the wind
speed counts. The crosswind part, sin 20° ≈ 34%, is ignored by the model.

**11. Losses both ways.**

- **Driving:** the motor, the controller and the battery's internal resistance all lose energy. The
  battery must supply wheel energy ÷ (0.95 × 0.97).
- **Charging:** energy is lost on the way in, so the stored energy is the array energy ×
  `charge_eff`.

</details>

<details>
<summary><b>Planner (12–16)</b></summary>

**12. Why bisection works, and when it might not.** It assumes that if a cruise speed is safe, every
slower speed is safe too. That is mostly true, because energy per km rises with speed. It can break
because of time-of-day effects. A different speed changes when the car reaches clouds, control stops
or the evening stop, and so changes how much it can charge. Bisection then finds one boundary between
safe and unsafe, not necessarily the fastest safe plan. If even 30 km/h breaks the floor, the planner
returns a 30 km/h plan marked `feasible: false`.

**13. `feasible: true` but `safe_under_p10: false`.** The plan works if the weather matches the
forecast band it was planned on, usually P50. If the day turns out as cloudy as P10, the battery goes
below the floor on that schedule. The team should expect to slow down if it turns cloudy, and run
`/replan` with the live state of charge regularly.

**14. Why `constant` is no faster but uses more energy.** It holds the planned average moving speed,
so its moving time is about the same. Where a speed limit caps it, it ends up slower. Because drag is
convex in air speed, pushing through headwinds at full speed costs more energy than the energy saved
by not speeding up in tailwinds. Same distance, about the same time, more energy, so it often breaks
the floor. On the flat, windless fallback route the two strategies are identical.

**15. What a DP optimiser could find that one cruise speed can't.**

- Speed chosen per segment, using the battery's charge as part of the decision.
- Drive harder under strong midday sun and gentler early and late in the day.
- Save energy before a band of cloud ahead.
- Arrive at the evening stop with just the right charge for evening charging.
- Use stops and time-of-day effects deliberately.

A single cruise speed can only scale everything up or down together.

**16. Why `weather_shift_h` moves clouds but not the sun.** Weather systems can arrive early or late,
but the sun's position is exact astronomy. The code takes the cloudiness at the shifted time
(forecast ÷ clear sky at t − shift) and multiplies it by the clear sky at the real time. Shifting the
raw irradiance would move sunrise by an hour, which is nonsense.

</details>

<details>
<summary><b>Satellite data (17–23)</b></summary>

**17. What each source contributes.**

| Source | Column it fills | Status |
|---|---|---|
| Copernicus DEM | `elevation_m`, then `slope_pct` | Planned |
| ESA WorldCover | `roughness_z0`, and the map's land-cover layer | Map working, column planned |
| Sentinel-2 NDVI | Seasonal adjustment of `roughness_z0` (no column of its own) | Planned |
| DEA Land Cover | Cross-check of WorldCover (no column) | Planned |

**18. Wind at 1 m over grassland (z0 = 0.03 m), 10 m forecast of 10 m/s.**

- ln(1/0.03) ÷ ln(10/0.03) = 3.51 ÷ 5.81 ≈ 0.60, so the car feels about **6.0 m/s**.
- The wind's own push scales with its square: 0.60² ≈ 0.36, about a third.
- The car's total drag depends on air speed (v + w). At 80 km/h it falls from (22.2 + 10)² to
  (22.2 + 6.0)², about 23% less drag.

**19. Why the log profile fails over trees and towns.** The formula only holds well above the
roughness elements. With z0 ≈ 0.8 m, a car at 1 m sits among the trees or buildings, where the flow
is sheltered and gusty. You would need a displacement height, and below z0 the logarithm even goes
negative. The formula also assumes a neutral atmosphere. Hot outback afternoons mix the air, which
flattens the profile and puts more wind near the ground.

**20. Why sample rasters along the corridor.** Continental rasters at 10–30 m are tens of gigabytes,
and we only need a thin strip about 30,000 points long. Cloud-hosted files (STAC/COG, or Earth
Engine) let us read just those pixels. The pipeline stores per-segment numbers (elevation, slope, z0)
plus the source item IDs for traceability. The rasters themselves, and the map tiles, stay in the
cloud, so the support-car laptop only needs small tables.

**21. Why a DEM can show a false climb.**

- The Copernicus DEM is a surface model, so it includes trees, buildings, embankments and cuttings.
- It has metres of radar noise.
- A 30 m pixel is wider than the road, and the road line and the DEM may be slightly misaligned.

One metre of noise over 100 m looks like a 1% grade. Fixes:

- Interpolate heights at the road centreline.
- Smooth along the route over several hundred metres.
- Measure grade over longer distances and clip impossible grades, beyond about 6–8% on a highway.
- Check against known heights at control stops.

**22. Why add Sentinel-2 NDVI, and why a composite.** WorldCover is one 2021 snapshot of land class.
Outback greenness changes with the season, rain and fire, and NDVI shows the conditions in the race
month. A composite is needed because optical images are blocked by clouds and shadows. A median of
several cloud-masked passes gives a clean, gap-free picture.

**23. What changes once real grades arrive.** Darwin and Adelaide are both near sea level, but the
road climbs to about 550–600 m around Alice Springs, then descends to Port Augusta. Lifting 260 kg by
580 m takes about 1.5 MJ, roughly 410 Wh or 13% of the battery.

- The northern half gets slower, with lower battery charge.
- The southern half gets faster.
- Overall the plan gets slightly slower, because descents don't return everything the climbs cost.

The most affected are tight-margin plans (low starting charge, planned on P10) and re-plans that
start in the climbing section.

</details>

<details>
<summary><b>Jobs and architecture (24–28)</b></summary>

**24. Why jobs live in the database.** A Python dictionary disappears when the container restarts or
redeploys, which free-tier containers do. It also isn't shared between processes. In the database,
completed jobs survive a restart. A running job's thread dies with the process and its row is left at
`running`. The next `GET /jobs/{id}` sees that the job was created before this process started and
marks it `failed` with "Interrupted by a server restart". This check assumes a single API process,
which is how the Dockerfile runs it.

**25. Why the job opens its own session.** The request's session closes when the response is sent,
which is before the background job runs. Sessions also aren't safe to share across threads. The
runner builds a new session on the same database (`sessionmaker(bind=db.get_bind())`), which also
makes it use the test database in tests.

**26. Why `/replan` and `/scenarios` answer directly.** A plan takes about 0.2 s, so three scenarios
take about 0.6 s. The web app waits for the answer and can cancel it, and these plans aren't stored.
`/plan/run` stores about 3,000 segment rows, and it is the endpoint expected to get slow. This should
change when a plan takes more than a few seconds, for example once the DP optimiser and its repeated
passes arrive. Proxies cut off requests at around 30 s. Then they should become background jobs too,
or move to a separate worker queue such as RQ once several users run them at the same time.

**27. Adding a new data source without breaking the others.**

- Write its output as a documented file (GeoParquet or COG) with a versioned schema in
  `docs/data-contracts.md`.
- Have the next stage read only that file, never call the new code directly.
- Bump the version when the file format changes.
- Keep a stub possible, so the stage can be replaced.
- Record provenance, such as the source image IDs.

**28. Getting a plan onto real data.**

1. `alembic upgrade head` to create the tables.
2. `python -m solar_race_planner.ingest.route`.
3. `python -m solar_race_planner.ingest.segments`.
4. Call `import_route_from_parquet()`; there is no command for it yet.
5. Fetch forecasts with `ingest/open_meteo.py`.
6. Load them into `weather_forecasts`. There is no loader yet; one would map the Parquet columns and
   call `insert_weather_forecasts`.

The forecasts must cover the plan's time window (12 h before the start to 8 days after) and lie within
50 km of each route point. Otherwise the planner falls back to clear sky for those points.

</details>
