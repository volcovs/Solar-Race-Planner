# Arrival-time <-> forecast loop (MOD-07)
# The weather the car meets depends on when it gets there, and that depends on the plan. Loop:
#   1. plan (MOD-06);
#   2. re-interpolate the forecast at the plan's arrival times (WX-06), every segment at its own time,
#      and drive the plan's speeds and stops again through the energy model (MOD-02): the check;
#   3. if the check takes the SoC below the floor, re-plan with a higher floor; stop when the check
#      holds or after `max_iterations` (4).
#
# Why the loop checks rather than only re-planning: the optimiser already reads the forecast at the
# arrival time of every way it tries (a 10-minute grid over the whole race), so planning again with
# the forecast at the new ETAs gives the same plan: the ETAs change by 0 min, the ticket's stop. What
# the optimiser does approximate is where and when it reads it: one segment, at one time, per stage
# (~15 km). The check reads every segment at its own time; when that finds less energy than the plan
# expected, the next plan keeps the difference as a margin above the floor.
#
# The margin only grows, so the loop cannot swing between two plans (the ticket's watch-out) and
# needs no damping. Each iteration is logged, for the back-test to show how it converged.
#
# Inputs: as optimise() (model/optimiser.py); the check also needs the plan and the start SoC.

from collections import defaultdict
from dataclasses import dataclass

import numpy as np
import pandas as pd

from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.model import energy_wh, poa_irradiance_w_m2
from solar_race_planner.model.optimiser import GRID_STEP_S, Plan, optimiser
from solar_race_planner.model.race_rules import RaceRules
from solar_race_planner.model.wind import DEFAULT_Z0_M, car_wind

MAX_ITERATIONS = 4  # the ticket's limit

# The check, one row per segment: the forecast at the segment's own time (what the car meets) and
# the SoC at its end. ghi_w_m2 and headwind_ms are what GET /forecast shows along the route (BE-04);
# array_w and motor_w, the mean power from the array and into the drivetrain there, are the plan's
# power curves (GET /plan, MOD-10).
CHECK_COLUMNS = [
    "segment_id",
    "km_end",
    "arrival_utc",
    "ghi_w_m2",
    "headwind_ms",
    "soc",
    "array_w",
    "motor_w",
]
# The log, one row per iteration. eta_change_min: the most any segment's ETA moved since the
# previous plan, nights left out (NaN for the first). planned/checked_min_soc: lowest SoC after a segment.
LOG_COLUMNS = [
    "iteration",
    "planning_floor",
    "finish_utc",
    "eta_change_min",
    "planned_min_soc",
    "checked_min_soc",
]


@dataclass(frozen=True)
class LoopResult:
    plan: Plan  # the last plan made
    check: pd.DataFrame  # its check (CHECK_COLUMNS)
    log: pd.DataFrame  # every iteration (LOG_COLUMNS)
    settled: bool  # True: the check keeps the SoC at or above the car's floor everywhere


def plan_until_consistent(
    car: CarConfig,
    segments: pd.DataFrame,
    weather,
    rules: RaceRules,
    start_utc,
    start_soc: float = 1.0,
    *,
    max_iterations: int = MAX_ITERATIONS,
    **options,  # passed to optimiser(): stops_done, stage_km, speeds_kmh, soc_step
) -> LoopResult:
    # Plan, check the plan against the forecast at its own ETAs, and plan again with a margin until
    # the check holds. Raises ValueError when not even the first plan is possible (as optimise()).
    # When a later plan with the margin is not possible, or after max_iterations, it returns the last
    # plan with settled=False: its check says where the SoC goes below the floor.
    if max_iterations < 1:
        raise ValueError(f"max_iterations must be >= 1, got {max_iterations}")
    floor = car.battery.min_soc
    planning_floor = floor
    plan_above = optimiser(car, segments, weather, rules, start_utc, start_soc, **options)  # laid out once
    rows, last = [], None
    for iteration in range(1, max_iterations + 1):
        try:
            plan = plan_above(planning_floor)
        except ValueError:
            if last is None:
                raise
            break  # no plan keeps this margin: keep the last one
        check = check_plan(car, segments, weather, rules, plan, start_soc)
        moved = np.nan if last is None else eta_change_min(last[0], plan)
        planned, checked = plan.segments.soc.to_numpy(), check.soc.to_numpy()
        rows.append((iteration, planning_floor, plan.finish_utc, moved, planned.min(), checked.min()))
        last = (plan, check)
        if checked.min() >= floor - 1e-9:
            return LoopResult(plan, check, pd.DataFrame(rows, columns=LOG_COLUMNS), settled=True)
        # The plan overrated the battery by up to this much: keep it as a margin above the floor
        planning_floor = max(planning_floor, floor + float(np.max(planned - checked)))
    return LoopResult(*last, pd.DataFrame(rows, columns=LOG_COLUMNS), settled=False)


def check_plan(
    car: CarConfig, segments: pd.DataFrame, weather, rules: RaceRules, plan: Plan, start_soc: float = 1.0
) -> pd.DataFrame:
    # Drive the plan's speeds and serve its stops again, segment by segment, with the forecast at each
    # segment's own time: the SoC the car would have if the plan's ETAs hold. It can go below the
    # floor (or below 0: the energy missing), which is what the check is for.
    seg = plan.segments
    route = segments.set_index("segment_id").loc[seg.segment_id.to_numpy()]
    speed_ms = seg.speed_kmh.to_numpy(dtype=float) / 3.6
    time_s = (seg.km_end - seg.km_start).to_numpy(dtype=float) * 1000 / speed_ms
    on_segment = pd.DatetimeIndex(seg.arrival_utc) - pd.to_timedelta(time_s / 2, unit="s")  # mid-way
    met = _weather_met(weather, route, on_segment)
    drive = energy_wh(
        car,
        time_s,
        speed_ms,
        met["poa"],
        met["temp_c"],
        headwind_ms=met["headwind"],
        crosswind_ms=met["crosswind"],
        grade=_column(route, "grade", 0.0),
        altitude_m=_column(route, "altitude_m", 0.0),
    )
    drive_wh = drive.battery_wh

    # Each stop charges where it is: after `p` segments, at the last segment driven (the first one for
    # a stop before the car moves)
    edges = np.append(seg.km_start.to_numpy(dtype=float), float(seg.km_end.iloc[-1]))
    charges = defaultdict(list)
    for stop in plan.stops.itertuples():
        p = int(np.abs(edges - stop.km).argmin())
        charges[p].append(_parked_wh(car, weather, rules, route.iloc[[max(p - 1, 0)]], stop))

    capacity = car.battery.capacity_wh
    soc, socs = start_soc, np.empty(len(seg))
    for i in range(len(seg)):  # in time order: the stops before segment i, then segment i
        for wh in charges[i]:
            soc = min(1.0, soc + wh / capacity)
        soc = min(1.0, soc + drive_wh[i] / capacity)
        socs[i] = soc
    return pd.DataFrame(
        {
            "segment_id": seg.segment_id.to_numpy(),
            "km_end": seg.km_end.to_numpy(),
            "arrival_utc": seg.arrival_utc.to_numpy(),
            "ghi_w_m2": met["ghi"],
            "headwind_ms": met["headwind"],
            "soc": socs,
            "array_w": drive.in_wh / (time_s / 3600),
            "motor_w": drive.out_wh / (time_s / 3600),
        }
    )


def _parked_wh(car: CarConfig, weather, rules: RaceRules, where: pd.DataFrame, stop) -> float:
    # What the array puts in the battery during a stop, in the periods the rules let it charge, from the
    # forecast at `where` (one segment) every 10 minutes (the middle of each piece)
    total = 0.0
    for start, end in rules.charging(stop.start_utc, stop.end_utc, stop.km):
        span_s = (end - start).total_seconds()
        n = max(1, int(np.ceil(span_s / GRID_STEP_S)))
        piece_s = span_s / n
        times = pd.Timestamp(start) + pd.to_timedelta((np.arange(n) + 0.5) * piece_s, unit="s")
        met = _weather_met(weather, where.iloc[np.zeros(n, dtype=int)], times)
        # Both parts of the wind: parked, the whole wind is the air that cools the array
        parked = energy_wh(
            car,
            piece_s,
            0.0,
            met["poa"],
            met["temp_c"],
            headwind_ms=met["headwind"],
            crosswind_ms=met["crosswind"],
        )
        total += float(parked.battery_wh.sum())
    return total


def _weather_met(weather, route: pd.DataFrame, times: pd.DatetimeIndex) -> dict[str, np.ndarray]:
    # The forecast on each row of `route` (indexed by segment_id) at its time (WX-06), as the energy
    # model takes it: irradiance on the array, air temperature, headwind and crosswind at car height
    rows = weather.interpolate(route.index.to_numpy(), times)
    ghi = rows.shortwave_radiation.to_numpy(dtype=float)
    dni = dhi = None  # DNI and DHI where the forecast gives them everywhere, else GHI split (Erbs)
    if {"direct_normal_irradiance", "diffuse_radiation"} <= set(rows.columns):
        given = rows[["direct_normal_irradiance", "diffuse_radiation"]]
        if not given.isna().any().any():
            dni, dhi = (given[c].to_numpy(dtype=float) for c in given.columns)
    lat, lon = route.lat.to_numpy(dtype=float), route.lon.to_numpy(dtype=float)
    headwind, crosswind = car_wind(
        rows.wind_speed_10m.to_numpy(dtype=float),
        rows.wind_direction_10m.to_numpy(dtype=float),
        _column(route, "z0_m", DEFAULT_Z0_M),
        route.heading_deg.to_numpy(dtype=float),
    )
    return {
        "ghi": ghi,
        "poa": poa_irradiance_w_m2(times, lat, lon, ghi, dni, dhi),
        "temp_c": rows.temperature_2m.to_numpy(dtype=float),
        "headwind": headwind,
        "crosswind": crosswind,
    }


def eta_change_min(before: Plan, after: Plan) -> float:
    # The most any segment's ETA moved between two plans of the same segments, in minutes, with the
    # nights left out: a night that starts 100 m earlier would otherwise move the ETAs in between by
    # ~15 h, though the car is only seconds earlier or later
    return float(np.max(np.abs(_driving_clock(after) - _driving_clock(before)))) / 60


def _driving_clock(plan: Plan) -> np.ndarray:
    # Seconds from the start to each segment's end, less the nights before it
    arrival = plan.segments.arrival_utc
    seconds = (arrival - pd.Timestamp(plan.start_utc)).dt.total_seconds().to_numpy()
    for night in plan.stops[plan.stops.kind == "night"].itertuples():
        parked_s = (night.end_utc - night.start_utc).total_seconds()
        seconds = seconds - np.where(arrival >= night.end_utc, parked_s, 0.0)
    return seconds


def _column(route: pd.DataFrame, name: str, default: float) -> np.ndarray:
    # An optional column as floats, `default` where it is absent or missing
    if name not in route.columns:
        return np.full(len(route), default)
    return route[name].fillna(default).to_numpy(dtype=float)
