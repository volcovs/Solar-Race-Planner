"""Race planner: the speed plan that finishes soonest without taking the battery below its floor.

The plan comes from the MOD modules (MOD-10): the speed optimiser (MOD-06, dynamic programming over
stages and SoC) under the race rules (MOD-05), in its arrival-time loop (MOD-07, which checks the plan
against the forecast at its own ETAs and re-plans with a margin), and the SoC band from the risk check
(MOD-08: the same speeds and stops on the P10 and P90 days). `model/plan_bridge.py` turns the stored
route, forecast and race config into their inputs, and the plan back into the series the API answers
with. One plain result for a full plan, a re-plan from live state and each what-if scenario alike, so
the API only has to validate, run and serialise.

Data: route segments and forecasts from the database when it has them. Without them it plans on the
race config's corridor (flat, the official control-stop km) under clear skies, and says so in
`provenance`, so the result is never mistaken for one made on real data.

`Weather`, `Route` and `RaceRules` here also serve GET /route and GET /forecast (serve/views.py).
"""

import bisect
import hashlib
import json
import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import yaml

from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.forecast_loop import check_plan, plan_until_consistent
from solar_race_planner.model.optimiser import optimise
from solar_race_planner.model.plan_bridge import (
    band_weathers,
    moving_kmh,
    plan_series,
    race_days,
    race_rules_for,
    route_segments,
)
from solar_race_planner.model.risk import check_risk
from solar_race_planner.model.wind import DEFAULT_Z0_M

RACE_CONFIG = Path("configs/race.bwsc.yaml")
MODEL_NAME = "dp_forecast_loop_v1"

STEP_KM = 1.0
TIMEZONE = "Australia/Darwin"  # the race clock (no daylight saving)
MIN_CRUISE_KMH = 30.0
# The optimiser's settings (MOD-06) for the API, which answers /replan and /scenarios while the user
# waits: 25 km stages (the ticket's 10-25) and 1 % SoC bins take ~2 s for the whole race, against
# ~3 s for 15 km and 0.5 %, and finish under a minute later in five days (0.01 %). Speeds from 40 km/h
# leave room for a re-plan on a low battery.
PLAN_OPTIONS = {"speeds_kmh": tuple(range(40, 111, 5)), "stage_km": 25.0, "soc_step": 0.01}
NO_FLOOR = -1000.0  # a battery floor no plan reaches: to drive a speed whatever it does to the battery
FORECAST_MAX_GAP_S = 3 * 3600.0  # further than this from any forecast time: clear sky instead
FORECAST_MAX_KM = 50.0  # further than this from any forecast point: clear sky instead

Band = Literal["p10", "p50", "p90"]
BANDS: tuple[Band, ...] = ("p10", "p50", "p90")
# Without a forecast: clear sky is the optimistic case; the others are assumed fractions of it.
CLEAR_SKY_BAND_FACTORS = {"p10": 0.8, "p50": 0.95, "p90": 1.0}


class PlannerInputError(ValueError):
    """Inputs the planner cannot plan with; the message is safe to show to a user."""


# --------------------------------------------------------------------------------------------------
# Inputs and outputs


@dataclass(frozen=True)
class PlanInputs:
    """Everything one plan depends on besides the route and the forecast."""

    start_km: float
    start_time: datetime
    start_soc: float
    car: CarConfig
    weather: Band = "p50"  # the forecast band the speeds are planned on
    weather_shift_h: float = 0.0  # clouds this many hours later (+) or earlier (-) than forecast
    cda_factor: float = 1.0
    strategy: Literal["planned", "constant"] = "planned"
    # When the race set off, if earlier than start_time (a re-plan from the road): race days are
    # numbered from its local date. None: from this plan's own start.
    race_start: datetime | None = None


@dataclass(frozen=True)
class Stop:
    kind: Literal["start", "control_stop", "finish"]
    name: str
    km: float


@dataclass
class PlanResult:
    """One plan, as aligned series (one value per km point) and a summary."""

    inputs: PlanInputs
    stops: list[Stop]
    days: list[dict]
    km: list[float]
    time_utc: list[datetime]
    speed_kmh: list[float]
    soc: dict[Band, list[float]]
    solar_power_w: list[float]
    motor_power_w: list[float]
    cruise_kmh: float  # the average moving speed
    feasible: bool  # the planned band stays at or above min_soc
    first_unsafe_km: float | None = None  # where the P10 day first goes below min_soc (MOD-08)
    provenance: dict = field(default_factory=dict)

    @property
    def finish_eta(self) -> datetime:
        return self.time_utc[-1]

    @property
    def total_time_hours(self) -> float:
        return (self.finish_eta - self.inputs.start_time).total_seconds() / 3600.0

    @property
    def safe_under_p10(self) -> bool:
        return min(self.soc["p10"]) >= self.inputs.car.battery.min_soc - 1e-9

    def to_response(self, plan_id: str | None = None, created_at: datetime | None = None) -> dict:
        """The JSON-safe `PlanResponse` the web app reads (frontend/src/lib/plan.ts), plus a summary."""
        inputs = self.inputs
        return {
            "plan_id": plan_id or str(uuid.uuid4()),
            "created_at": _iso(created_at or datetime.now(UTC)),
            "timezone": TIMEZONE,
            "min_soc": inputs.car.battery.min_soc,
            "stops": [{"kind": s.kind, "name": s.name, "km": round(s.km, 3)} for s in self.stops],
            "days": self.days,
            "km": [round(k, 3) for k in self.km],
            "time_utc": [_iso(t) for t in self.time_utc],
            "speed_kmh": [round(v, 2) for v in self.speed_kmh],
            "soc": [round(s, 4) for s in self.soc[inputs.weather]],
            "soc_p10": [round(s, 4) for s in self.soc["p10"]],
            "soc_p90": [round(s, 4) for s in self.soc["p90"]],
            "start_time": _iso(inputs.start_time),
            "finish_eta": _iso(self.finish_eta),
            "total_time_hours": round(self.total_time_hours, 3),
            "safe_under_p10": self.safe_under_p10,
            "first_unsafe_km": None if self.first_unsafe_km is None else round(self.first_unsafe_km, 3),
            "feasible": self.feasible,
            "cruise_kmh": round(self.cruise_kmh, 2),
            "inputs": {
                "start_km": inputs.start_km,
                "start_soc": inputs.start_soc,
                "weather": inputs.weather,
                "weather_shift_h": inputs.weather_shift_h,
                "cda_factor": inputs.cda_factor,
                "strategy": inputs.strategy,
                "car": inputs.car.name,
            },
            "provenance": self.provenance,
        }


def car_profile_hash(car: CarConfig) -> str:
    return hashlib.sha256(json.dumps(car.model_dump(), sort_keys=True).encode()).hexdigest()


def validate_inputs(inputs: PlanInputs, route_end_km: float | None = None) -> None:
    """Raise PlannerInputError for inputs that cannot give a meaningful plan."""
    car = inputs.car
    numbers = {
        "start_km": inputs.start_km,
        "start_soc": inputs.start_soc,
        "weather_shift_h": inputs.weather_shift_h,
        "cda_factor": inputs.cda_factor,
    }
    for name, value in numbers.items():
        if not math.isfinite(value):
            raise PlannerInputError(f"{name} must be a finite number.")
    if inputs.start_time.tzinfo is None:
        raise PlannerInputError("start_time must include a time zone (UTC).")
    if not 0.0 <= inputs.start_soc <= 1.0:
        raise PlannerInputError("start_soc must be between 0 and 1.")
    if not 0.5 <= inputs.cda_factor <= 2.0:
        raise PlannerInputError("cda_factor must be between 0.5 and 2.")
    if abs(inputs.weather_shift_h) > 12:
        raise PlannerInputError("weather_shift_h must be within ±12 hours.")
    if inputs.weather not in BANDS:
        raise PlannerInputError("weather must be p10, p50 or p90.")
    if inputs.strategy not in ("planned", "constant"):
        raise PlannerInputError("strategy must be planned or constant.")
    if inputs.start_km < 0 or (route_end_km is not None and inputs.start_km >= route_end_km):
        raise PlannerInputError("start_km must be on the route, before the finish.")
    positive = {
        "mass_kg": car.mass_kg,
        "cda_m2": car.cda_m2,
        "crr": car.crr,
        "max_speed_kmh": car.max_speed_kmh,
        "array.area_m2": car.array.area_m2,
        "battery.capacity_wh": car.battery.capacity_wh,
    }
    for name, value in positive.items():
        if not (math.isfinite(value) and value > 0):
            raise PlannerInputError(f"car.{name} must be a positive number.")
    fractions = {
        "drivetrain_eff": car.drivetrain_eff,
        "array.efficiency": car.array.efficiency,
        "battery.charge_eff": car.battery.charge_eff,
        "battery.discharge_eff": car.battery.discharge_eff,
    }
    for name, value in fractions.items():
        if not (math.isfinite(value) and 0 < value <= 1):
            raise PlannerInputError(f"car.{name} must be above 0 and at most 1.")
    if not 0 <= car.battery.min_soc < 1:
        raise PlannerInputError("car.battery.min_soc must be at least 0 and below 1.")
    if car.max_speed_kmh < MIN_CRUISE_KMH:
        raise PlannerInputError(f"car.max_speed_kmh must be at least {MIN_CRUISE_KMH:g}.")


# --------------------------------------------------------------------------------------------------
# Race rules, route and weather


@dataclass(frozen=True)
class RaceRules:
    drive_from_h: float
    drive_until_h: float
    control_stop_s: float
    charging_windows_h: tuple[tuple[float, float], ...]
    start_name: str
    finish_name: str
    finish_km: float
    control_stops: tuple[tuple[str, float, float | None, float | None], ...]  # name, km, lat, lon
    start_latlon: tuple[float, float]
    finish_latlon: tuple[float, float]
    config: dict = field(default_factory=dict, compare=False, repr=False)  # the parsed race config

    @classmethod
    def from_yaml(cls, path: Path = RACE_CONFIG) -> "RaceRules":
        race = yaml.safe_load(path.read_text(encoding="utf-8"))
        route = race["route"]
        return cls(
            config=race,
            drive_from_h=_hours(race["driving_window"][0]),
            drive_until_h=_hours(race["driving_window"][1]),
            control_stop_s=float(race["control_stop_minutes"]) * 60.0,
            charging_windows_h=tuple((_hours(a), _hours(b)) for a, b in race["static_charging_windows"]),
            start_name=route["start"]["name"],
            finish_name=route["finish"]["name"],
            finish_km=float(route["finish"]["km"]),
            control_stops=tuple(
                (s["name"], float(s["km"]), s.get("lat"), s.get("lon")) for s in race["control_stops"]
            ),
            start_latlon=(route["start"]["lat"], route["start"]["lon"]),
            finish_latlon=(route["finish"]["lat"], route["finish"]["lon"]),
        )


@dataclass(frozen=True)
class RoutePoint:
    """One planning step's start: what the road is like from here to the next point."""

    km: float
    lat: float
    lon: float
    grade: float  # rise / run
    heading_deg: float  # direction of travel, degrees clockwise from north
    speed_limit_kmh: float
    z0_m: float = DEFAULT_Z0_M  # roadside roughness length (DAT-05), for the wind at car height


@dataclass(frozen=True)
class Route:
    points: list[RoutePoint]  # ordered by km
    end_km: float
    stops: list[tuple[str, float]]  # control stops: name, km
    source: str


def route_from_segments(segments: Sequence, rules: RaceRules) -> Route:
    """The route in STEP_KM steps from stored 100 m segments (anything with the RouteSegment columns)."""
    if len(segments) < 2:
        raise ValueError("Need at least two route segments.")
    spacing_km = segments[-1].km - segments[-2].km
    end_km = segments[-1].km + max(spacing_km, 0.0)

    bins: dict[int, list] = {}
    for seg in segments:
        bins.setdefault(int(seg.km // STEP_KM), []).append(seg)
    points = []
    for index in sorted(bins):
        group = bins[index]
        east = sum(math.sin(math.radians(s.heading_deg)) for s in group)
        north = sum(math.cos(math.radians(s.heading_deg)) for s in group)
        points.append(
            RoutePoint(
                km=index * STEP_KM,
                lat=group[0].latitude,
                lon=group[0].longitude,
                grade=sum(s.slope_pct for s in group) / len(group) / 100.0,
                heading_deg=math.degrees(math.atan2(east, north)) % 360.0,
                speed_limit_kmh=min(s.speed_limit_kmh for s in group),
                z0_m=_log_mean(getattr(s, "roughness_z0", None) or DEFAULT_Z0_M for s in group),
            )
        )
    stops = [(s.control_stop_name or "Control stop", s.km) for s in segments if s.is_control_stop]
    return Route(points=points, end_km=end_km, stops=stops, source="database route_segments")


def nominal_route(rules: RaceRules) -> Route:
    """The corridor from the race config alone: flat, straight between known places, official stop km."""
    anchors = [(0.0, *rules.start_latlon)]
    anchors += [(km, lat, lon) for _, km, lat, lon in rules.control_stops if lat is not None]
    anchors.append((rules.finish_km, *rules.finish_latlon))
    anchor_km = [a[0] for a in anchors]

    points = []
    for i in range(math.ceil(rules.finish_km / STEP_KM)):
        km = i * STEP_KM
        j = min(max(bisect.bisect_right(anchor_km, km) - 1, 0), len(anchors) - 2)
        (k0, lat0, lon0), (k1, lat1, lon1) = anchors[j], anchors[j + 1]
        f = (km - k0) / (k1 - k0)
        heading = math.degrees(math.atan2((lon1 - lon0) * math.cos(math.radians(lat0)), lat1 - lat0)) % 360.0
        points.append(
            RoutePoint(
                km=km,
                lat=lat0 + f * (lat1 - lat0),
                lon=lon0 + f * (lon1 - lon0),
                grade=0.0,
                heading_deg=heading,
                speed_limit_kmh=130.0,  # NT open-road limit; the car's own maximum usually binds first
            )
        )
    stops = [(name, km) for name, km, _, _ in rules.control_stops]
    return Route(points=points, end_km=rules.finish_km, stops=stops, source="race config corridor (flat)")


def clear_sky_ghi(lat: float, lon: float, t: float) -> float:
    """Clear-sky irradiance, W/m^2, from the sun's height at epoch seconds `t` (0 after dark).

    The same simple curve the web app's sample data uses: 1050 * sin(elevation)^1.2.
    """
    date = datetime.fromtimestamp(t, UTC)
    day_of_year = date.timetuple().tm_yday + (date.hour + date.minute / 60) / 24
    declination = -math.radians(23.44) * math.cos(2 * math.pi / 365 * (day_of_year + 10))
    hour_angle = math.radians(15 * (date.hour + date.minute / 60 + date.second / 3600 + lon / 15 - 12))
    lat_r = math.radians(lat)
    sin_h = math.sin(lat_r) * math.sin(declination) + math.cos(lat_r) * math.cos(declination) * math.cos(
        hour_angle
    )
    return 0.0 if sin_h <= 0 else 1050.0 * sin_h**1.2


@dataclass(frozen=True)
class WeatherSample:
    ghi: dict[Band, float]
    headwind_ms: float
    temp_c: float


class Weather:
    """Irradiance, wind and temperature at a route point and time; clear sky where there's no forecast."""

    def __init__(self, forecasts: Sequence = ()):
        # km -> time-sorted rows; for the same km and valid time the latest issue wins.
        latest: dict[tuple[float, float], object] = {}
        for f in forecasts:
            key = (round(float(f.km), 3), _as_utc(f.valid_time).timestamp())
            if key not in latest or _as_utc(f.issued_at) > _as_utc(latest[key].issued_at):
                latest[key] = f
        by_km: dict[float, list[tuple[float, object]]] = {}
        for (km, t), f in latest.items():
            by_km.setdefault(km, []).append((t, f))
        self._km = sorted(by_km)
        self._series = {km: sorted(rows, key=lambda r: r[0]) for km, rows in by_km.items()}
        self._times = {km: [t for t, _ in rows] for km, rows in self._series.items()}
        self.rows = list(latest.values())  # the latest issue's row per km and time, for the planner
        self.issued_at = max((_as_utc(f.issued_at) for f in latest.values()), default=None)
        self.source = "database weather_forecasts" if self._km else "clear sky (no forecast)"
        self.clear_sky_samples = 0
        self.samples = 0

    def at(self, point: RoutePoint, t: float, shift_h: float = 0.0) -> WeatherSample:
        self.samples += 1
        t_forecast = t - shift_h * 3600.0
        row = self._forecast(point.km, t_forecast)
        clear_now = clear_sky_ghi(point.lat, point.lon, t)
        if row is None:
            self.clear_sky_samples += 1
            return WeatherSample({b: clear_now * CLEAR_SKY_BAND_FACTORS[b] for b in BANDS}, 0.0, 25.0)

        ghi_bands = _forecast_bands(row)
        if shift_h:
            # The clouds move in time; the sun does not. Carry the clear-sky index across.
            clear_then = clear_sky_ghi(point.lat, point.lon, t_forecast)
            ghi_bands = {
                b: (min(max(g / clear_then, 0.0), 1.2) if clear_then > 50.0 else 1.0) * clear_now
                for b, g in ghi_bands.items()
            }
        headwind = row["wind_speed_ms"] * math.cos(math.radians(row["wind_dir_deg"] - point.heading_deg))
        return WeatherSample(ghi_bands, headwind, row["temp_c"])

    def _forecast(self, km: float, t: float) -> dict | None:
        """Forecast values at the nearest forecast km, linear in time; None if there's none close enough."""
        if not self._km:
            return None
        i = bisect.bisect_left(self._km, km)
        near = min(self._km[max(i - 1, 0) : i + 1], key=lambda k: abs(k - km))
        if abs(near - km) > FORECAST_MAX_KM:
            return None
        times, rows = self._times[near], self._series[near]
        j = bisect.bisect_left(times, t)
        if j < len(times) and times[j] == t:
            return _row_values(rows[j][1])
        before = rows[j - 1] if j > 0 else None
        after = rows[j] if j < len(rows) else None
        if before and after and after[0] - before[0] <= 2 * FORECAST_MAX_GAP_S:
            w = (t - before[0]) / (after[0] - before[0])
            a, b = _row_values(before[1]), _row_values(after[1])
            values = {k: a[k] + w * (b[k] - a[k]) for k in a if k != "wind_dir_deg"}
            values["wind_dir_deg"] = a["wind_dir_deg"] if w < 0.5 else b["wind_dir_deg"]
            return values
        nearest = min((r for r in (before, after) if r), key=lambda r: abs(r[0] - t))
        return _row_values(nearest[1]) if abs(nearest[0] - t) <= FORECAST_MAX_GAP_S else None


def _row_values(f) -> dict:
    return {
        "ghi_w_m2": float(f.ghi_w_m2 or 0.0),
        "ghi_p10": float(f.ghi_p10 or 0.0),
        "ghi_p50": float(f.ghi_p50 or 0.0),
        "ghi_p90": float(f.ghi_p90 or 0.0),
        "wind_speed_ms": float(f.wind_speed_ms or 0.0),
        "wind_dir_deg": float(f.wind_dir_deg or 0.0),
        "temp_c": float(f.temp_c if f.temp_c is not None else 25.0),
    }


def _forecast_bands(row: dict) -> dict[Band, float]:
    """P10/P50/P90 irradiance; a forecast without bands has its single value as P50, ±20% / +10%."""
    if row["ghi_p10"] or row["ghi_p50"] or row["ghi_p90"]:
        p50 = row["ghi_p50"] or row["ghi_w_m2"]
        return {"p10": row["ghi_p10"] or 0.8 * p50, "p50": p50, "p90": row["ghi_p90"] or 1.1 * p50}
    g = row["ghi_w_m2"]
    return {"p10": 0.8 * g, "p50": g, "p90": 1.1 * g}


@dataclass
class PlanningData:
    """Route, weather and rules, loaded once and shared by every plan made from them."""

    route: Route
    weather: Weather
    rules: RaceRules

    def provenance(self, plan_notes: Sequence[str] = ()) -> dict:
        notes = []
        if self.route.source.startswith("race config"):
            notes.append("No route in the database: planned on the race config's flat corridor.")
        notes += plan_notes
        return {
            "model_name": MODEL_NAME,
            "dataset_id": self.route.source,
            "weather_source": self.weather.source,
            "weather_issued_at": _iso(self.weather.issued_at) if self.weather.issued_at else None,
            "notes": " ".join(notes) or None,
        }


def load_planning_data(session, start_time: datetime, rules: RaceRules | None = None) -> PlanningData:
    """Route and forecasts from the database (through storage.access), each falling back on its own."""
    from solar_race_planner.storage import access

    rules = rules or RaceRules.from_yaml()
    segments = access.get_route_segments(session)
    route = route_from_segments(segments, rules) if len(segments) >= 2 else nominal_route(rules)
    start = _as_utc(start_time)
    forecasts = access.get_forecasts_between(session, start - timedelta(hours=12), start + timedelta(days=8))
    return PlanningData(route=route, weather=Weather(forecasts), rules=rules)


# --------------------------------------------------------------------------------------------------
# Planning


def plan_race(data: PlanningData, inputs: PlanInputs) -> PlanResult:
    """The fastest plan from `inputs` that keeps the planned band's battery at or above min_soc.

    `planned`: the DP optimiser (MOD-06) in its arrival-time loop (MOD-07) on the requested band; when
    no speed keeps the floor, the slowest speed, not feasible. `constant`: that plan's average moving
    speed, held everywhere the limits allow, whatever it does to the battery (so `feasible` may be
    false). Either way the SoC band and `first_unsafe_km` are MOD-08's: the same speeds and stops on
    the P10 and P90 days.
    """
    validate_inputs(inputs, data.route.end_km)
    car = inputs.car.model_copy(update={"cda_m2": inputs.car.cda_m2 * inputs.cda_factor})
    rules = race_rules_for(data.rules.config, data.route)
    segments = route_segments(data.route, rules, inputs.start_km)
    weathers, assumed_band = band_weathers(data.weather.rows, data.route, segments, inputs.weather_shift_h)
    planned_on = weathers[inputs.weather]
    start = _as_utc(inputs.start_time)
    stops_done = sum(1 for stop in rules.stops if stop.km <= inputs.start_km + 1e-9)  # behind the car

    def drive(at_kmh: float):  # one speed, through the rules, whatever it does to the battery
        free = car.model_copy(update={"battery": car.battery.model_copy(update={"min_soc": NO_FLOOR})})
        options = {**PLAN_OPTIONS, "speeds_kmh": [at_kmh]}
        return optimise(
            free, segments, planned_on, rules, start, inputs.start_soc, stops_done=stops_done, **options
        )

    notes = []
    try:
        loop = plan_until_consistent(
            car, segments, planned_on, rules, start, inputs.start_soc, stops_done=stops_done, **PLAN_OPTIONS
        )
        plan = loop.plan
    except ValueError:
        slowest = PLAN_OPTIONS["speeds_kmh"][0]
        plan = drive(slowest)
        notes.append(f"No speed keeps the battery above its floor: this is the slowest, {slowest} km/h.")
    cruise = moving_kmh(plan)
    if inputs.strategy == "constant":
        plan = drive(cruise)

    risk = check_risk(car, segments, weathers["p50"], rules, plan, inputs.start_soc,
                      weather_p10=weathers["p10"], weather_p90=weathers["p90"])  # fmt: skip
    check = check_plan(car, segments, planned_on, rules, plan, inputs.start_soc)  # the planned band
    socs = {"p10": risk.band.soc_p10, "p50": risk.band.soc, "p90": risk.band.soc_p90}
    series = plan_series(plan, start, inputs.start_soc, socs, check.array_w, check.motor_w)

    if assumed_band:
        notes.append("The forecast has no ensemble band: P10 and P90 assumed as 80 % and 110 % of its sun.")
    share = planned_on.clear_sky_share(plan.segments.segment_id, plan.segments.arrival_utc)
    if data.weather.rows and share > 0:
        notes.append(f"{share:.0%} of the route was beyond the forecast and used clear sky.")

    start_name = data.rules.start_name if inputs.start_km <= 0.05 else "Re-plan point"
    stops = [
        Stop("start", start_name, inputs.start_km),
        *(
            Stop("control_stop", s.name, s.km)
            for s in rules.stops
            if inputs.start_km < s.km < data.route.end_km
        ),
        Stop("finish", data.rules.finish_name, data.route.end_km),
    ]
    return PlanResult(
        inputs=inputs,
        stops=stops,
        days=race_days(plan, inputs.start_km, race_start=inputs.race_start),
        km=series["km"],
        time_utc=series["time_utc"],
        speed_kmh=series["speed_kmh"],
        soc={band: [min(max(s, 0.0), 1.0) for s in values] for band, values in series["soc"].items()},
        solar_power_w=series["solar_power_w"],
        motor_power_w=series["motor_power_w"],
        cruise_kmh=cruise,
        feasible=bool(check.soc.min() >= car.battery.min_soc - 1e-9),
        first_unsafe_km=risk.first_unsafe_km,
        provenance=data.provenance(notes),
    )


# --------------------------------------------------------------------------------------------------
# Helpers


def _log_mean(values) -> float:
    """The mean of logarithms, back as a value: how roughness lengths average over a stretch."""
    logs = [math.log(v) for v in values]
    return math.exp(sum(logs) / len(logs))


def _hours(hhmm: str) -> float:
    h, m = str(hhmm).split(":")
    return int(h) + int(m) / 60


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _iso(dt: datetime) -> str:
    return _as_utc(dt).isoformat().replace("+00:00", "Z")
