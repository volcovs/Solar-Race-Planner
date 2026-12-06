"""Race planner: the speed plan that finishes soonest without taking the battery below its floor.

The route is cut into ~1 km steps. Each step's energy comes from the physics in `model.py`; the race
rules (driving window, control stops, static charging windows) come from the race config. The planner
looks for the highest cruise speed whose plan keeps the battery at or above `min_soc` all race, easing
off into headwinds. It returns one plain result for a full plan, a re-plan from live state and each
what-if scenario alike, so the API only has to validate, run and serialise.

Data: route segments and forecasts from the database when it has them. Without them it plans on the
race config's corridor (flat, the official control-stop km) under clear skies, and says so in
`provenance`, so the result is never mistaken for one made on real data.
"""

import bisect
import hashlib
import json
import math
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml

from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.model import energy_wh

RACE_CONFIG = Path("configs/race.bwsc.yaml")
MODEL_NAME = "cruise_bisection_v1"

STEP_KM = 1.0
TIMEZONE = "Australia/Darwin"  # the race clock (no daylight saving)
MIN_CRUISE_KMH = 30.0
CRUISE_ITERATIONS = 12  # bisection steps: (max - min) / 2**12 is well under 0.1 km/h
HEADWIND_EASE_PER_MS = 0.03  # 3% slower per m/s of headwind (and faster with a tailwind)
PARKED_SAMPLE_S = 600.0  # irradiance sampled every 10 minutes while parked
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
    cruise_kmh: float
    feasible: bool  # the planned band stays at or above min_soc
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

    @classmethod
    def from_yaml(cls, path: Path = RACE_CONFIG) -> "RaceRules":
        race = yaml.safe_load(path.read_text(encoding="utf-8"))
        route = race["route"]
        return cls(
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

    def provenance(self) -> dict:
        notes = []
        if self.route.source.startswith("race config"):
            notes.append("No route in the database: planned on the race config's flat corridor.")
        if self.weather.samples and self.weather.clear_sky_samples:
            share = self.weather.clear_sky_samples / self.weather.samples
            notes.append(f"{share:.0%} of weather samples had no forecast close enough and used clear sky.")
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

    `planned`: the highest cruise speed (by bisection) that stays above the floor, eased into
    headwinds. `constant`: that plan's average moving speed, held everywhere the limits allow,
    whatever it does to the battery (so `feasible` may be false).
    """
    validate_inputs(inputs, data.route.end_km)
    car = inputs.car.model_copy(update={"cda_m2": inputs.car.cda_m2 * inputs.cda_factor})
    sim = _Simulator(data, inputs, car)

    slow, fast = MIN_CRUISE_KMH, car.max_speed_kmh
    best = sim.run(_planned_speed(slow))
    feasible = best.feasible
    if feasible:
        top = sim.run(_planned_speed(fast))
        if top.feasible:
            best, slow = top, fast
        else:
            for _ in range(CRUISE_ITERATIONS):
                mid = (slow + fast) / 2
                trial = sim.run(_planned_speed(mid))
                if trial.feasible:
                    best, slow = trial, mid
                else:
                    fast = mid
    cruise = slow
    result = best

    if inputs.strategy == "constant":
        constant = result.average_moving_kmh()
        result = sim.run(lambda point, sample, soc: constant)
        cruise = constant
        feasible = result.feasible

    return result.to_plan(cruise, feasible, data.provenance())


SpeedPolicy = Callable[[RoutePoint, WeatherSample, float], float]


def _planned_speed(cruise_kmh: float) -> SpeedPolicy:
    def speed(point: RoutePoint, sample: WeatherSample, soc: float) -> float:
        return cruise_kmh * (1.0 - HEADWIND_EASE_PER_MS * sample.headwind_ms)

    return speed


@dataclass
class _Run:
    inputs: PlanInputs
    stops: list[Stop]
    km: list[float]
    time_utc: list[float]
    speed_kmh: list[float]
    soc: dict[Band, list[float]]
    solar_power_w: list[float]
    motor_power_w: list[float]
    days: list[dict]
    moving_s: float
    feasible: bool

    def average_moving_kmh(self) -> float:
        return (self.km[-1] - self.km[0]) / (self.moving_s / 3600.0) if self.moving_s else 0.0

    def to_plan(self, cruise_kmh: float, feasible: bool, provenance: dict) -> PlanResult:
        return PlanResult(
            inputs=self.inputs,
            stops=self.stops,
            days=self.days,
            km=self.km,
            time_utc=[datetime.fromtimestamp(t, UTC) for t in self.time_utc],
            speed_kmh=self.speed_kmh,
            soc={b: [min(max(s, 0.0), 1.0) for s in self.soc[b]] for b in BANDS},
            solar_power_w=self.solar_power_w,
            motor_power_w=self.motor_power_w,
            cruise_kmh=cruise_kmh,
            feasible=feasible,
            provenance=provenance,
        )


class _Simulator:
    """Drives the route from the live state under one speed policy, tracking SoC in all three bands."""

    def __init__(self, data: PlanningData, inputs: PlanInputs, car: CarConfig):
        self.data, self.inputs, self.car = data, inputs, car
        self.rules = data.rules
        self.zone = ZoneInfo(TIMEZONE)
        route = data.route
        start_km, end_km = inputs.start_km, route.end_km

        # Step boundaries: the live km, then every grid km after it, then the finish.
        kms = [start_km] + [p.km for p in route.points if start_km < p.km < end_km] + [end_km]
        point_km = [p.km for p in route.points]
        self.steps: list[tuple[float, float, RoutePoint]] = []
        for a, b in zip(kms, kms[1:], strict=False):
            i = max(bisect.bisect_right(point_km, a) - 1, 0)
            self.steps.append((a, b, route.points[i]))

        ahead = sorted((km, name) for name, km in route.stops if start_km < km < end_km)
        self.stop_km = [km for km, _ in ahead]
        start_name = self.rules.start_name if start_km <= 0.05 else "Re-plan point"
        self.stops = [
            Stop("start", start_name, start_km),
            *(Stop("control_stop", name, km) for km, name in ahead),
            Stop("finish", self.rules.finish_name, end_km),
        ]

    # Local race clock helpers -------------------------------------------------------------------

    def _local_hour(self, t: float) -> float:
        local = datetime.fromtimestamp(t, self.zone)
        return local.hour + local.minute / 60 + local.second / 3600

    def _at_local_hour(self, t: float, hour: float, days_ahead: int = 0) -> float:
        local = datetime.fromtimestamp(t, self.zone)
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=days_ahead)
        return (midnight + timedelta(hours=hour)).timestamp()

    def _driving_time(self, t: float) -> float:
        """`t`, or the next start of driving hours if it's outside them."""
        hour = self._local_hour(t)
        if self.rules.drive_from_h <= hour < self.rules.drive_until_h:
            return t
        days = 0 if hour < self.rules.drive_from_h else 1
        return self._at_local_hour(t, self.rules.drive_from_h, days)

    def _local_day(self, t: float) -> int:
        return datetime.fromtimestamp(t, self.zone).toordinal()

    # The drive -------------------------------------------------------------------------------------

    def run(self, policy: SpeedPolicy) -> _Run:
        inputs, car, weather, rules = self.inputs, self.car, self.data.weather, self.rules
        cap_wh = car.battery.capacity_wh
        floor = car.battery.min_soc
        shift = inputs.weather_shift_h

        soc = {b: inputs.start_soc for b in BANDS}
        feasible = True

        def step_energy(duration_s: float, v_ms: float, sample: WeatherSample, grade: float = 0.0):
            """model.energy_wh for every band at once: battery change (Wh, after the charge and
            discharge efficiencies) per band, array power (W) per band and drivetrain power (W)."""
            e = energy_wh(
                car,
                duration_s,
                v_ms,
                [sample.ghi[b] for b in BANDS],
                sample.temp_c,
                headwind_ms=sample.headwind_ms,
                grade=grade,
            )
            hours = duration_s / 3600.0
            battery_wh = {b: float(e.battery_wh[i]) for i, b in enumerate(BANDS)}
            array_w = {b: float(e.in_wh[i]) / hours for i, b in enumerate(BANDS)}
            return battery_wh, array_w, float(e.out_wh) / hours

        def charge(battery_wh: dict[Band, float]) -> None:
            nonlocal feasible
            for b in BANDS:
                soc[b] = min(soc[b] + battery_wh[b] / cap_wh, 1.0)
            if soc[inputs.weather] < floor - 1e-9:
                feasible = False

        def park(point: RoutePoint, t0: float, t1: float, windows_only: bool) -> None:
            """Charge from the array while parked between t0 and t1 (only in charging windows overnight)."""
            t = t0
            while t < t1:
                dt = min(PARKED_SAMPLE_S, t1 - t)
                mid = t + dt / 2
                if not windows_only or self._in_charging_window(mid):
                    sample = weather.at(point, mid, shift)
                    charge(step_energy(dt, 0.0, sample)[0])
                t += dt

        t = inputs.start_time.timestamp()
        depart = self._driving_time(t)
        first_point = self.steps[0][2]
        park(first_point, t, depart, windows_only=True)

        out_km, out_t, out_v = [], [], []
        out_soc: dict[Band, list[float]] = {b: [] for b in BANDS}
        out_solar, out_motor = [], []
        days: list[dict] = []
        day_no, day_start_km = 1, inputs.start_km
        first_day = self._local_day(depart)
        moving_s = 0.0
        stop_i = 0

        def record(km: float, when: float, v: float, solar_w: float, motor_w: float) -> None:
            out_km.append(km)
            out_t.append(when)
            out_v.append(v)
            for b in BANDS:
                out_soc[b].append(soc[b])
            out_solar.append(solar_w)
            out_motor.append(motor_w)

        t = depart
        for a, b_km, point in self.steps:
            length_m = (b_km - a) * 1000.0
            sample = weather.at(point, t, shift)
            v_kmh = policy(point, sample, soc[inputs.weather])
            v_kmh = min(max(v_kmh, MIN_CRUISE_KMH / 2), car.max_speed_kmh, point.speed_limit_kmh)
            v_ms = v_kmh / 3.6
            dt = length_m / v_ms
            sample = weather.at(point, t + dt / 2, shift)
            battery_wh, array_w, motor_w = step_energy(dt, v_ms, sample, point.grade)
            record(a, t, v_kmh, array_w[inputs.weather], motor_w)
            charge(battery_wh)
            t += dt
            moving_s += dt

            if stop_i < len(self.stop_km) and b_km >= self.stop_km[stop_i] - 1e-9:
                park(point, t, t + rules.control_stop_s, windows_only=False)
                t += rules.control_stop_s
                stop_i += 1
            if b_km < self.data.route.end_km and self._local_hour(t) >= rules.drive_until_h:
                morning = self._driving_time(t)
                park(point, t, morning, windows_only=True)
                days.append({"day": day_no, "start_km": round(day_start_km, 3), "end_km": round(b_km, 3)})
                day_no = self._local_day(morning) - first_day + 1
                day_start_km = b_km
                t = morning

        record(self.steps[-1][1], t, out_v[-1], 0.0, 0.0)  # the finish: speed carried from the last step
        days.append({"day": day_no, "start_km": round(day_start_km, 3), "end_km": round(out_km[-1], 3)})
        return _Run(
            inputs=inputs,
            stops=self.stops,
            km=out_km,
            time_utc=out_t,
            speed_kmh=out_v,
            soc=out_soc,
            solar_power_w=out_solar,
            motor_power_w=out_motor,
            days=days,
            moving_s=moving_s,
            feasible=feasible,
        )

    def _in_charging_window(self, t: float) -> bool:
        hour = self._local_hour(t)
        return any(a <= hour < b for a, b in self.rules.charging_windows_h)


# --------------------------------------------------------------------------------------------------
# Helpers


def _hours(hhmm: str) -> float:
    h, m = str(hhmm).split(":")
    return int(h) + int(m) / 60


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _iso(dt: datetime) -> str:
    return _as_utc(dt).isoformat().replace("+00:00", "Z")
