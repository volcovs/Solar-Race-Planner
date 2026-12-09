"""SAMPLE plan, conditions and scenarios for the assistant until the plan API exists (BE-04, BE-05).

Made-up clouds and wind on a 3,000 km route, the same rules as the frontend mock
(`frontend/src/mocks/api.ts`): a cruise speed found by bisection so the car finishes with about 20 %
battery, eased into headwinds and near the battery floor, driving 08:00–17:00 local with 30-minute
control stops. Battery use comes from the energy model (MOD-02). Every result says `sample: true`.
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.model import segment_energy_wh, solar_energy_wh

TIMEZONE = ZoneInfo("Australia/Darwin")
START = datetime(2025, 8, 24, 8, 30, tzinfo=TIMEZONE)
LENGTH_KM = 3000
STEP_KM = 1.0
CONTROL_STOPS_KM = tuple(range(300, LENGTH_KM, 300))
DRIVE_FROM_H, DRIVE_UNTIL_H = 8, 17
CONTROL_STOP = timedelta(minutes=30)
FINISH_SOC = 0.2
CLOUD_KM_PER_H = 80  # a cloud shift of one hour moves the clouds this far along the route
WEATHER = {"p10": (0.85, 1.5), "p50": (1.0, 0.0), "p90": (1.1, -1.5)}  # sun factor, added headwind m/s


@dataclass(frozen=True)
class Scenario:
    weather_shift_h: float = 0.0  # clouds this many hours earlier (−) or later (+)
    weather: str = "p50"
    start_soc: float = 1.0
    cda_factor: float = 1.0
    strategy: str = "planned"  # or "constant": the planned average speed all race


AS_FORECAST = Scenario()


def sunlight_share(km: float, shift_h: float = 0.0) -> float:
    """Made-up clouds laid along the route: the share of sunlight that gets through (0.4–1)."""
    x = km - CLOUD_KM_PER_H * shift_h
    cloud = min(max(0.5 + 0.5 * math.sin(x / 97) + 0.3 * math.sin(x / 41 + 1), 0), 1)
    return 1 - 0.6 * min(max((cloud - 0.6) / 0.4, 0), 1)


def headwind_ms(km: float, extra: float = 0.0) -> float:
    """Made-up wind along the route, m/s: + against the car."""
    return 3 * math.sin(km / 180) + 2 * math.sin(km / 53 + 2) + extra


def clear_sky_w_m2(t: datetime) -> float:
    local = t.astimezone(TIMEZONE)
    hour = local.hour + local.minute / 60
    height = math.sin(math.pi * (hour - 6.25) / 11.5)
    return 1050 * height**1.2 if height > 0 else 0.0


def simulate(
    car: CarConfig, scenario: Scenario, cruise_kmh: float | None = None, constant_kmh: float | None = None
):
    """Drive the route in 1 km steps; one record per km with the plan and its conditions."""
    sun, extra_wind = WEATHER[scenario.weather]
    car = car.model_copy(update={"cda_m2": car.cda_m2 * scenario.cda_factor})
    floor = car.battery.min_soc
    t, soc, records = START, scenario.start_soc, []
    stops = list(CONTROL_STOPS_KM)
    km = 0.0
    while True:
        share = sunlight_share(km, scenario.weather_shift_h)
        ghi = min(1100.0, sun * clear_sky_w_m2(t) * share)
        wind = headwind_ms(km, extra_wind)
        headwind_factor = 1 - 0.03 * wind
        reserve_factor = 0.4 + 0.6 * min(max((soc - floor) / 0.1, 0), 1)
        planned = (cruise_kmh or 70) * headwind_factor * reserve_factor
        speed = constant_kmh or min(max(planned, 15), car.max_speed_kmh)
        records.append(
            {
                "km": km,
                "time": t,
                "speed_kmh": speed,
                "cruise_kmh": constant_kmh or cruise_kmh or 70,
                "soc": soc,
                "ghi_w_m2": ghi,
                "sunlight_share": share,
                "headwind_ms": wind,
                "headwind_factor": headwind_factor,
                "reserve_factor": reserve_factor,
            }
        )
        if km >= LENGTH_KM:
            return records
        hours = STEP_KM / speed
        # battery_wh is what the battery gains (charge > 0); 25 °C air, flat array taking the GHI.
        energy = segment_energy_wh(car, STEP_KM * 1000, speed / 3.6, ghi, 25.0, headwind_ms=wind)
        net_wh = -float(energy.battery_wh)
        soc = min(max(soc - net_wh / car.battery.capacity_wh, 0.02), 1.0)
        t += timedelta(hours=hours)
        km += STEP_KM
        departure = t
        if stops and km >= stops[0]:
            stops.pop(0)
            departure += CONTROL_STOP
        local = departure.astimezone(TIMEZONE)
        if local.hour >= DRIVE_UNTIL_H:
            departure = (local + timedelta(days=1)).replace(
                hour=DRIVE_FROM_H, minute=0, second=0, microsecond=0
            )
        while t < departure:  # parked: the array charges the battery while the sun is up
            gained_wh = float(solar_energy_wh(car, sun * clear_sky_w_m2(t), 600))
            soc = min(soc + gained_wh / car.battery.capacity_wh, 1.0)
            t += timedelta(minutes=10)
        t = departure


@lru_cache(maxsize=32)
def plan(car: CarConfig, scenario: Scenario = AS_FORECAST) -> tuple[dict, ...]:
    """The plan for a scenario: the fastest cruise speed that still finishes with about 20 % battery."""
    slow, fast = 20.0, car.max_speed_kmh
    for _ in range(12):
        cruise = (slow + fast) / 2
        if simulate(car, scenario, cruise_kmh=cruise)[-1]["soc"] > FINISH_SOC:
            slow = cruise
        else:
            fast = cruise
    records = simulate(car, scenario, cruise_kmh=slow)
    if scenario.strategy == "constant":
        average = LENGTH_KM / sum(STEP_KM / r["speed_kmh"] for r in records[:-1])
        records = simulate(car, scenario, constant_kmh=average)
    return tuple(records)
