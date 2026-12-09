# Speed optimiser (MOD-06)
# Choose a speed for every stretch of road so the car reaches the finish as early as possible
# without the battery ever going below the car's floor (battery.min_soc).
#
# How:
#   1. Stages: the route is cut at every control stop, clock border and the finish, and each piece
#      into equal stages of at most `stage_km` (10-25 km). One speed per stage, from `speeds_kmh`
#      (50-110 km/h in 5 km/h steps); on each 100 m segment it is capped by the segment's speed
#      limit and the car's top speed.
#   2. Dynamic programming over (stage boundary, SoC bin): a state is the car at a boundary at a
#      time with a SoC; per SoC bin (`soc_step`, 0.5 %) only the earliest state is kept. A transition
#      drives one stage at one speed: energy from the energy model (MOD-02) with the weather at the
#      time the car is on the stage, and the race rules (MOD-05) for the driving window, control
#      stops, nights and charging.
#   3. A transition is dropped if the SoC goes below the floor on any segment. The earliest state at
#      the finish is traced back to a speed per segment, with its ETAs and SoC.
#
# Approximations (the ticket asks to state them):
#   - One state per SoC bin, the earliest. Arriving later with more sun ahead can be better, and such
#     a state is lost when it shares a bin with an earlier one. Smaller bins keep more of them but
#     run slower; test_optimiser.py compares 0.5 % with 0.25 % on a short stretch.
#   - A state keeps its exact SoC (the bin only groups states), so rounding never adds up and the
#     plan's SoC is what the energy model gives.
#   - Sun and weather are read at one segment in the middle of each stage, at the middle of the time
#     the car spends on it (after a night on the way, the next morning's), from a 10-minute grid made
#     once: pvlib is too slow to call for every segment of every state, and a stage takes ~10 minutes.
#     The road (length, slope, heading, speed limit) is per segment.
#   - When the driving window closes, the car finishes the segment it is on (at most 100 m) and
#     stops there; the seconds past the window cost the rules' penalty.
#
# Inputs:
#   car       <- car profile (configs/car.reference.yaml, model/car.py)
#   segments  <- segments.parquet (DAT-02): segment_id, km_start, km_end, lat, lon, heading_deg,
#                speed_limit_kmh; optional grade, altitude_m (DEM ticket, not built yet: 0) and z0_m
#                (DAT-05). From where the car is to the finish, in driving order.
#   weather   <- SegmentWeather (WX-06, ingest/interpolate.py), or anything with the same
#                interpolate(segment_ids, times) -> shortwave_radiation, temperature_2m,
#                wind_speed_10m, wind_direction_10m (+ direct_normal_irradiance, diffuse_radiation)
#   rules     <- RaceRules (MOD-05, model/race_rules.py), on the same km as the segments
#   start_utc, start_soc <- when the car is at the first segment's start, and its battery then

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from itertools import pairwise

import numpy as np
import pandas as pd

from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.model import energy_wh, poa_irradiance_w_m2
from solar_race_planner.model.race_rules import KM_TOLERANCE, Kind, RaceRules
from solar_race_planner.model.wind import DEFAULT_Z0_M, wind_at_height

DEFAULT_STAGE_KM = 15.0  # longest stage; the ticket suggests 10-25 km
DEFAULT_SPEEDS_KMH = tuple(range(50, 111, 5))  # 50, 55, ..., 110
DEFAULT_SOC_STEP = 0.005  # SoC bin: 0.5 %
GRID_STEP_S = 600.0  # sun and weather every 10 minutes
SPARE_DAYS = 2  # the weather grid covers the slowest possible drive plus this

SEGMENT_COLUMNS = ["segment_id", "km_start", "km_end", "lat", "lon", "heading_deg", "speed_limit_kmh"]
WEATHER_COLUMNS = ["shortwave_radiation", "temperature_2m", "wind_speed_10m", "wind_direction_10m"]
# Plan.segments: one row per segment. arrival_utc and soc at the segment's end.
PLAN_COLUMNS = ["segment_id", "km_start", "km_end", "speed_kmh", "arrival_utc", "soc"]
# Plan.stops: control stops and nights in order. kind: control_stop or night.
STOP_COLUMNS = ["kind", "km", "start_utc", "end_utc", "soc_start", "soc_end"]


@dataclass(frozen=True)
class Plan:
    segments: pd.DataFrame  # PLAN_COLUMNS
    stops: pd.DataFrame  # STOP_COLUMNS
    start_utc: datetime
    finish_utc: datetime
    final_soc: float
    min_soc: float  # the lowest SoC on the way, never below the car's floor

    @property
    def total_time(self) -> timedelta:
        return self.finish_utc - self.start_utc


def make_stages(segments: pd.DataFrame, rules: RaceRules, stage_km: float = DEFAULT_STAGE_KM) -> np.ndarray:
    # Stage boundaries as positions in `segments` (0 = the first segment's start, len = the last one's
    # end): a cut at every control stop, clock border and the finish, then each piece into equal
    # stages of at most stage_km.
    if stage_km <= 0:
        raise ValueError(f"stage_km must be > 0, got {stage_km}")
    edges = _edges(segments)
    bounds = [0]
    for a, b in pairwise(sorted({0, *_fixed_points(segments, rules)})):
        n = min(b - a, max(1, math.ceil((edges[b] - edges[a]) / stage_km - 1e-9)))
        bounds += np.round(np.linspace(a, b, n + 1)).astype(int)[1:].tolist()
    return np.array(bounds)


def optimise(
    car: CarConfig,
    segments: pd.DataFrame,
    weather,
    rules: RaceRules,
    start_utc: datetime,
    start_soc: float = 1.0,
    *,
    stops_done: int | None = None,  # control stops served already; default: those behind the start
    stage_km: float = DEFAULT_STAGE_KM,
    speeds_kmh=DEFAULT_SPEEDS_KMH,
    soc_step: float = DEFAULT_SOC_STEP,
) -> Plan:
    # The fastest plan from the first segment's start to the finish with the SoC never below the
    # car's floor. Raises ValueError when no speed in speeds_kmh can keep it there.
    options = {"stops_done": stops_done, "stage_km": stage_km, "speeds_kmh": speeds_kmh, "soc_step": soc_step}
    return optimiser(car, segments, weather, rules, start_utc, start_soc, **options)(car.battery.min_soc)


def optimiser(
    car: CarConfig,
    segments: pd.DataFrame,
    weather,
    rules: RaceRules,
    start_utc: datetime,
    start_soc: float = 1.0,
    *,
    stops_done: int | None = None,
    stage_km: float = DEFAULT_STAGE_KM,
    speeds_kmh=DEFAULT_SPEEDS_KMH,
    soc_step: float = DEFAULT_SOC_STEP,
):
    # optimise() as a function of the floor: floor -> the fastest plan with the SoC never below it.
    # The route, rules and weather are laid out once (most of the work), so re-planning with a margin
    # (MOD-07) only searches again. Each call raises ValueError as optimise() does.
    if soc_step <= 0:
        raise ValueError(f"soc_step must be > 0, got {soc_step}")
    trip = _Trip(car, segments, weather, rules, start_utc, stops_done, stage_km, speeds_kmh)

    def plan_above(floor: float) -> Plan:
        if not floor <= start_soc <= 1:
            raise ValueError(f"start_soc {start_soc} is outside {floor} .. 1")
        return trip.replay(trip.search(start_soc, soc_step, floor), start_soc)

    return plan_above


def _edges(segments: pd.DataFrame) -> np.ndarray:
    # km of every segment boundary: each start, then the last end
    return np.append(segments.km_start.to_numpy(dtype=float), float(segments.km_end.iloc[-1]))


def _fixed_points(segments: pd.DataFrame, rules: RaceRules) -> dict[int, float]:
    # Where the rules must be asked: each control stop and clock border ahead, and the finish, as
    # {boundary position in segments: the km to give the rules}.
    edges = _edges(segments)
    points = {len(segments): rules.finish.km}
    borders = [zone.until_km for zone in rules.zones[:-1]]
    for km in [*(stop.km for stop in rules.stops), *borders]:
        if edges[0] + KM_TOLERANCE < km < edges[-1] - KM_TOLERANCE:
            points[int(np.abs(edges - km).argmin())] = km
    return points


@dataclass
class _States:
    # States at one stage boundary, one per SoC bin. Times in s since the start.
    t: np.ndarray
    soc: np.ndarray
    close: np.ndarray  # when the driving window the car is in closes
    parent: np.ndarray | None = None  # the state at the previous boundary it came from
    speed: np.ndarray | None = None  # the speed (index in _Trip.speeds) it drove the stage at


@dataclass
class _Leg:
    # One stage driven from S states at V speeds: (S, V) arrays, and (S, V, N) per segment
    end: np.ndarray  # time at the stage's end
    soc: np.ndarray  # SoC at the stage's end
    low: np.ndarray  # lowest SoC on the way
    close: np.ndarray  # when the window closes at the end (another day after a night on the way)
    speed_kmh: np.ndarray  # (V, N)
    arrival: np.ndarray  # (S, V, N) time at each segment's end
    socs: np.ndarray  # (S, V, N) SoC at each segment's end
    cut: np.ndarray  # first segment driven after a night on the way; N if none
    nights: dict = field(default_factory=dict)  # (s, v) -> the night's events


class _Trip:
    # The route, rules and weather laid out as arrays for the search.

    def __init__(self, car, segments, weather, rules, start_utc, stops_done, stage_km, speeds_kmh):
        missing = [c for c in SEGMENT_COLUMNS if c not in segments.columns]
        if missing:
            raise ValueError(f"segments is missing columns: {missing}")
        if segments.empty or segments[SEGMENT_COLUMNS].isna().any().any():
            raise ValueError("segments must have rows and no missing values (NaN)")
        if start_utc.utcoffset() is None:
            raise ValueError("start_utc must be timezone-aware (UTC)")
        edges = _edges(segments)
        contiguous = np.allclose(segments.km_end.iloc[:-1], segments.km_start.iloc[1:])
        if np.any(np.diff(edges) <= 0) or not contiguous:
            raise ValueError("segments must be contiguous and in driving order")
        if abs(edges[-1] - rules.finish.km) > 0.01:
            raise ValueError(f"segments end at km {edges[-1]:g}, the finish is at km {rules.finish.km:g}")
        limit = segments.speed_limit_kmh.to_numpy(dtype=float)
        speeds = np.unique(np.minimum(np.asarray(speeds_kmh, dtype=float), car.max_speed_kmh))
        if np.any(limit <= 0) or not len(speeds) or speeds[0] <= 0:
            raise ValueError("speed limits and speeds_kmh must be > 0")

        self.car, self.rules, self.start_utc = car, rules, start_utc
        self.segment_id = segments.segment_id.to_numpy()
        self.km_start = edges[:-1]
        self.km_end = edges[1:]
        self.length_m = np.diff(edges) * 1000
        self.limit = np.minimum(limit, car.max_speed_kmh)
        heading = np.radians(segments.heading_deg.to_numpy(dtype=float))
        self.sin_heading, self.cos_heading = np.sin(heading), np.cos(heading)
        self.grade = _column(segments, "grade", 0.0)
        self.altitude_m = _column(segments, "altitude_m", 0.0)
        self.speeds = speeds

        self.bounds = make_stages(segments, rules, stage_km)
        points = _fixed_points(segments, rules)
        self.rules_km = [points.get(i, edges[i]) for i in self.bounds]  # where the car is, for the rules
        self.fixed = [i in points for i in self.bounds]  # the rules must be asked there
        stop_km = np.array([stop.km for stop in rules.stops])
        if stops_done is None:
            stops_done = int(np.sum(stop_km < edges[0] - KM_TOLERANCE))
        if not 0 <= stops_done <= len(stop_km):
            raise ValueError(f"stops_done must be 0..{len(stop_km)}")
        self.stops_done = stops_done
        # Control stops served when the car leaves each boundary
        self.done = [max(stops_done, int(np.sum(stop_km <= km + KM_TOLERANCE))) for km in self.rules_km]
        self._lay_out_weather(weather, segments)

    # ------------------------------------------------------------ weather on a 10-minute grid

    def _lay_out_weather(self, weather, segments):
        # Sun, air and wind at one segment in the middle of each stage, every 10 minutes from the
        # start until the slowest possible drive would end (plus SPARE_DAYS), and the energy the
        # array puts in the battery while the car is parked there.
        middle = (self.bounds[:-1] + self.bounds[1:]) // 2
        slowest_h = np.sum(self.length_m / 1000 / np.minimum(self.speeds[0], self.limit))
        opens, closes = (
            datetime.combine(date.min, c) for c in (self.rules.drive_from, self.rules.drive_until)
        )
        days = math.ceil(slowest_h / ((closes - opens).total_seconds() / 3600)) + SPARE_DAYS
        n = int(days * 86_400 / GRID_STEP_S) + 1
        k = len(middle)
        offsets_s = np.tile(np.arange(n) * GRID_STEP_S, k)  # the 10-minute steps, once per stage
        all_times = pd.Timestamp(self.start_utc) + pd.to_timedelta(offsets_s, unit="s")
        rows = weather.interpolate(np.repeat(self.segment_id[middle], n), all_times)
        missing = [c for c in WEATHER_COLUMNS if c not in rows.columns]
        if missing:
            raise ValueError(f"the weather is missing columns: {missing}")
        if rows[WEATHER_COLUMNS].isna().any().any():
            raise ValueError(f"the weather has missing values (NaN) in {WEATHER_COLUMNS}")

        ghi = rows.shortwave_radiation.to_numpy(dtype=float)
        dni = dhi = None  # DNI and DHI where the forecast gives them everywhere, else GHI split (Erbs)
        if {"direct_normal_irradiance", "diffuse_radiation"} <= set(rows.columns):
            given = rows[["direct_normal_irradiance", "diffuse_radiation"]]
            if not given.isna().any().any():
                dni, dhi = (given[c].to_numpy(dtype=float) for c in given.columns)
        lat = np.repeat(segments.lat.to_numpy(dtype=float)[middle], n)
        lon = np.repeat(segments.lon.to_numpy(dtype=float)[middle], n)
        poa = poa_irradiance_w_m2(all_times, lat, lon, ghi, dni, dhi).reshape(k, n)
        temp_c = rows.temperature_2m.to_numpy(dtype=float).reshape(k, n)

        z0 = np.repeat(_column(segments, "z0_m", DEFAULT_Z0_M)[middle], n)
        wind = wind_at_height(rows.wind_speed_10m.to_numpy(dtype=float), z0).reshape(k, n)
        wind_from = np.radians(rows.wind_direction_10m.to_numpy(dtype=float)).reshape(k, n)
        # The wind as a vector (east, north) towards where it blows from, so it interpolates in time
        wind_east, wind_north = wind * np.sin(wind_from), wind * np.cos(wind_from)
        self.conditions = np.stack([poa, temp_c, wind_east, wind_north], axis=1)  # (stage, 4, step)

        # Parked: only the sun counts. Battery power (W), then its running total (Wh) from the start.
        parked_w = energy_wh(self.car, 3600.0, 0.0, poa, temp_c, headwind_ms=wind).battery_wh
        steps_wh = (parked_w[:, 1:] + parked_w[:, :-1]) / 2 * GRID_STEP_S / 3600
        self.parked_wh = np.concatenate([np.zeros((k, 1)), np.cumsum(steps_wh, axis=1)], axis=1)

    # ------------------------------------------------------------ rules

    def _utc(self, t: float) -> datetime:
        return self.start_utc + timedelta(seconds=float(t))

    def _s(self, when: datetime) -> float:
        return (when - self.start_utc).total_seconds()

    def _settle(self, k: int, t: float, km: float, stops_done: int):
        # Serve what the rules say happens at km at time t before the car may drive on: control
        # stops, nights. The array charges in the periods the rules give (stage k's weather).
        # Returns (when the car may drive, when that window closes, [(kind, start, end, charge Wh)]).
        events = []
        t = self._s(self._utc(t))  # to the microsecond, as the rules count
        while True:
            event = self.rules.next_event(self._utc(t), km, stops_done)
            if event.kind in (Kind.DRIVE, Kind.FINISH):
                return t, self._s(event.end_utc), events
            charged = self.parked_wh[k]
            charge_wh = sum(
                float(_lerp(charged, self._s(b)) - _lerp(charged, self._s(a))) for a, b in event.charging
            )
            end = self._s(event.end_utc)
            events.append((event.kind.value, t, end, charge_wh))
            stops_done += event.kind == Kind.CONTROL_STOP
            t = end

    # ------------------------------------------------------------ one stage

    def _drive(self, k: int, states: _States, speeds: np.ndarray) -> _Leg:
        # Drive stage k from every state at every speed.
        a, b = self.bounds[k], self.bounds[k + 1]
        n_seg = b - a
        speed_kmh = np.minimum(speeds[:, None], self.limit[a:b])  # (V, N)
        dt = self.length_m[a:b] / (speed_kmh / 3.6)  # (V, N) s on each segment
        begin = states.t[:, None, None] + (np.cumsum(dt, axis=1) - dt)  # (S, V, N) when each starts
        late = begin >= states.close[:, None, None]  # starts after the window closed: after a night
        cut = np.where(late.any(axis=2), late.argmax(axis=2), n_seg)  # (S, V)

        shape = cut.shape
        stopped = begin[:, :, -1] + dt[:, -1]  # (S, V) when the car stops: the stage's end or the night
        ready = np.zeros(shape)  # when it drives on after the night
        night_wh = np.zeros(shape)  # what the array charged in it
        close = np.broadcast_to(states.close[:, None], shape).copy()
        nights = {}
        for s, v in zip(*np.nonzero(cut < n_seg), strict=True):
            stopped[s, v] = begin[s, v, cut[s, v]]
            km = self.km_start[a + cut[s, v]]
            ready[s, v], close[s, v], nights[s, v] = self._settle(k, stopped[s, v], km, self.done[k])
            night_wh[s, v] = sum(e[3] for e in nights[s, v])
        begin = begin + (ready - stopped)[:, :, None] * late
        arrival = begin + dt

        # Sun and weather at the middle of the time on the stage; after a night, the next morning's
        conditions = _lerp(self.conditions[k], (states.t[:, None] + stopped) / 2)[..., None]  # (4, S, V, 1)
        if nights:
            morning = _lerp(self.conditions[k], (ready + arrival[:, :, -1]) / 2)[..., None]
            conditions = np.where(late, morning, conditions)
        poa, temp_c, wind_e, wind_n = conditions
        sin_h, cos_h = self.sin_heading[a:b], self.cos_heading[a:b]
        energy = energy_wh(
            self.car,
            dt,
            speed_kmh / 3.6,
            poa,
            temp_c,
            headwind_ms=wind_e * sin_h + wind_n * cos_h,
            crosswind_ms=wind_e * cos_h - wind_n * sin_h,
            grade=self.grade[a:b],
            altitude_m=self.altitude_m[a:b],
        )

        # SoC changes in order: before segment i the night's charge (only at `cut`), then segment i.
        capacity = self.car.battery.capacity_wh
        steps = np.zeros((*shape, 2 * n_seg))
        steps[:, :, 1::2] = energy.battery_wh / capacity
        s, v = np.nonzero(cut < n_seg)
        steps[s, v, 2 * cut[s, v]] = night_wh[s, v] / capacity
        # A full battery takes no more: soc_i = min(1, soc_(i-1) + step_i). Written without a loop:
        # soc_i = total_i + min(soc_0, 1 - total_j for every j <= i), total = the steps summed so far.
        total = np.cumsum(steps, axis=2)
        socs = total + np.minimum.accumulate(np.minimum(states.soc[:, None, None], 1 - total), axis=2)
        socs = socs[:, :, 1::2]  # after each segment
        low = np.minimum(states.soc[:, None], socs.min(axis=2))
        return _Leg(arrival[:, :, -1], socs[:, :, -1], low, close, speed_kmh, arrival, socs, cut, nights)

    def _arrive(self, k: int, leg: _Leg, ok: np.ndarray):
        # At the boundary after stage k: ask the rules where they must be asked (control stop,
        # border, finish) or when the window has closed; elsewhere the car drives on.
        ready, soc, close = leg.end.copy(), leg.soc.copy(), leg.close.copy()
        events = {}
        ask = ok & (self.fixed[k + 1] | (leg.end >= leg.close))
        for s, v in zip(*np.nonzero(ask), strict=True):
            ready[s, v], close[s, v], events[s, v] = self._settle(
                k, leg.end[s, v], self.rules_km[k + 1], self.done[k]
            )
            soc[s, v] = min(1.0, soc[s, v] + sum(e[3] for e in events[s, v]) / self.car.battery.capacity_wh)
        return ready, soc, close, events

    # ------------------------------------------------------------ search and plan

    def _start(self, start_soc: float):
        t, close, events = self._settle(0, 0.0, self.rules_km[0], self.stops_done)
        soc = min(1.0, start_soc + sum(e[3] for e in events) / self.car.battery.capacity_wh)
        return _States(np.array([t]), np.array([soc]), np.array([close])), events

    def search(self, start_soc: float, soc_step: float, floor: float) -> list[int]:
        # The dynamic programme: the speed (index in self.speeds) for each stage on the earliest way
        # to the finish with the SoC never below `floor`.
        layers = [self._start(start_soc)[0]]
        for k in range(len(self.bounds) - 1):
            leg = self._drive(k, layers[-1], self.speeds)
            ok = leg.low >= floor - 1e-12
            if not ok.any():
                raise ValueError(
                    f"no speed in {self.speeds.min():g}..{self.speeds.max():g} km/h keeps the SoC above "
                    f"the floor ({floor:.0%}) beyond km {self.rules_km[k]:g}"
                )
            ready, soc, close, _ = self._arrive(k, leg, ok)
            parent, speed = np.nonzero(ok)
            t, soc, close = ready[parent, speed], soc[parent, speed], close[parent, speed]
            # Per SoC bin the earliest state (the fuller one on a tie)
            bins = np.floor((soc - floor) / soc_step + 1e-9).astype(int)
            order = np.lexsort((-soc, t, bins))
            keep = order[np.r_[True, bins[order][1:] != bins[order][:-1]]]
            layers.append(_States(t[keep], soc[keep], close[keep], parent[keep], speed[keep]))

        best = int(np.lexsort((-layers[-1].soc, layers[-1].t))[0])
        speeds = []
        for layer in reversed(layers[1:]):
            speeds.append(int(layer.speed[best]))
            best = int(layer.parent[best])
        return speeds[::-1]

    def replay(self, speeds: list[int], start_soc: float) -> Plan:
        # Drive the chosen speeds again, keeping every segment's ETA and SoC and every stop.
        capacity = self.car.battery.capacity_wh
        state, events = self._start(start_soc)
        stops = _stops(events, self.rules_km[0], start_soc, capacity)
        parts = []
        for k, j in enumerate(speeds):
            a = self.bounds[k]
            leg = self._drive(k, state, self.speeds[[j]])
            cut = int(leg.cut[0, 0])
            if (0, 0) in leg.nights:
                before = leg.socs[0, 0, cut - 1] if cut else state.soc[0]
                stops += _stops(leg.nights[0, 0], self.km_start[a + cut], before, capacity)
            ready, soc, close, events = self._arrive(k, leg, np.ones((1, 1), dtype=bool))
            stops += _stops(events.get((0, 0), []), self.rules_km[k + 1], leg.soc[0, 0], capacity)
            parts.append((leg.speed_kmh[0], leg.arrival[0, 0], leg.socs[0, 0]))
            state = _States(ready[0], soc[0], close[0])

        speed_kmh, arrival, soc = (np.concatenate(p) for p in zip(*parts, strict=True))
        start = pd.Timestamp(self.start_utc)
        table = pd.DataFrame(
            {
                "segment_id": self.segment_id,
                "km_start": self.km_start,
                "km_end": self.km_end,
                "speed_kmh": speed_kmh,
                "arrival_utc": start + pd.to_timedelta(arrival, unit="s"),
                "soc": soc,
            }
        )
        stops_table = pd.DataFrame(stops, columns=STOP_COLUMNS)
        for c in ("start_utc", "end_utc"):
            stops_table[c] = start + pd.to_timedelta(stops_table[c].astype(float), unit="s")
        return Plan(
            segments=table,
            stops=stops_table,
            start_utc=self.start_utc,
            finish_utc=self._utc(state.t[0]),
            final_soc=float(state.soc[0]),
            min_soc=float(min(start_soc, soc.min())),
        )


def _stops(events, km: float, soc: float, capacity_wh: float) -> list[tuple]:
    # Rows for Plan.stops from _settle's events, the SoC rising with each one's charge
    rows = []
    for kind, start, end, charge_wh in events:
        soc_end = min(1.0, soc + charge_wh / capacity_wh)
        rows.append((kind, float(km), start, end, float(soc), float(soc_end)))
        soc = soc_end
    return rows


def _lerp(row: np.ndarray, t) -> np.ndarray:
    # Values every 10 minutes from the start (last axis of `row`) at times t (s since the start),
    # linear in between; before the first or after the last step, the nearest one
    n = row.shape[-1]
    x = np.clip(np.asarray(t, dtype=float) / GRID_STEP_S, 0, n - 1)
    i = np.minimum(x.astype(int), n - 2)
    w = x - i
    return row[..., i] * (1 - w) + row[..., i + 1] * w


def _column(segments: pd.DataFrame, name: str, default: float) -> np.ndarray:
    # An optional column as floats, `default` where it is absent or missing
    if name not in segments.columns:
        return np.full(len(segments), default)
    return segments[name].fillna(default).to_numpy(dtype=float)
