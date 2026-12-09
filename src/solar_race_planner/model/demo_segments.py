"""Demo: energy over 5 made-up segments at constant speeds (default 80 and 100 km/h).

No data and no network; needs pvlib (pip install -e ".[model]"). Run from the repo root:

    python -m solar_race_planner.model.demo_segments            # 80 and 100 km/h
    python -m solar_race_planner.model.demo_segments 60 90 110  # any constant speeds, km/h
    python -m solar_race_planner.model.demo_segments --ramp     # constant vs increasing speed
"""

import sys
from dataclasses import dataclass

from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.model import (
    aero_force_n,
    air_density_kg_m3,
    rolling_force_n,
    segment_energy_wh,
    wheel_power_w,
)

GHI = 800.0  # W/m^2 on the flat array, the same on every segment (no sun position in this demo)
TEMP_C = 25.0  # air temperature


@dataclass(frozen=True)
class Segment:  # a C struct
    length_m: float
    grade: float  # rise / run, + uphill
    headwind_ms: float  # + headwind, - tailwind


SEGMENTS = [
    Segment(2000, 0.000, 0.0),  # flat, calm
    Segment(3000, 0.010, 2.0),  # gentle climb, headwind
    Segment(1500, -0.008, -1.0),  # descent, tailwind
    Segment(2500, 0.020, 3.0),  # steeper climb, headwind
    Segment(1000, -0.012, 0.0),  # descent, calm
]

RAMP_KMH = [65, 80, 95, 105, 110]  # increasing speed, one value per segment


def equal_time_speed(segments: list[Segment], speeds_ms: list[float]) -> float:
    """Constant speed that covers the same distance in the same total time as `speeds_ms`."""
    total_m = 0.0
    total_s = 0.0
    for i in range(len(segments)):
        total_m += segments[i].length_m
        total_s += segments[i].length_m / speeds_ms[i]
    return total_m / total_s


def run(car: CarConfig, title: str, speeds_ms: list[float]) -> tuple[float, float, float, float]:
    """Print one table (a speed per segment) and return the totals: time s, drive Wh, sun Wh, battery Wh."""
    print(f"\n{title}")
    print("seg  len m  grade  wind  v km/h    t s  drive Wh  sun Wh  battery Wh")

    length_tot = 0.0
    t_tot = 0.0
    out_tot = 0.0
    in_tot = 0.0
    battery_tot = 0.0
    for i in range(len(SEGMENTS)):
        s = SEGMENTS[i]
        v = speeds_ms[i]
        e = segment_energy_wh(car, s.length_m, v, GHI, TEMP_C, headwind_ms=s.headwind_ms, grade=s.grade)
        length_tot += s.length_m
        t_tot += e.time_s
        out_tot += e.out_wh
        in_tot += e.in_wh
        battery_tot += e.battery_wh
        print(
            f"{i + 1:>3} {s.length_m:>6.0f} {s.grade:>6.3f} {s.headwind_ms:>5.1f} "
            f"{v * 3.6:>7.1f} {e.time_s:>6.0f} {e.out_wh:>9.1f} {e.in_wh:>7.1f} {e.battery_wh:>11.1f}"
        )

    blank = " " * 20
    print(f"sum {length_tot:>6.0f} {blank} {t_tot:>6.0f} {out_tot:>9.1f} {in_tot:>7.1f} {battery_tot:>11.1f}")
    print(f"    battery change: {battery_tot:+.1f} Wh  (+ = charges, - = drains)")
    return t_tot, out_tot, in_tot, battery_tot


def cube_table(car: CarConfig) -> None:
    """Flat road, no wind: show aero power ~ v^3 and aero energy per km ~ v^2."""
    rho = air_density_kg_m3(TEMP_C)
    print(f"\nFlat road, no wind, air {rho:.3f} kg/m^3: what each speed costs")
    print(" v km/h  P aero W  P roll W  P wheel W  Wh/km (wheel)")
    for v_kmh in (36, 72, 108):
        v = v_kmh / 3.6
        p_aero = aero_force_n(car, v, 0.0, rho) * v
        p_roll = rolling_force_n(car) * v
        p_wheel = wheel_power_w(car, v, 0.0, 0.0, rho)
        wh_per_km = p_wheel * (1000 / v) / 3600
        print(f"{v_kmh:>7} {p_aero:>9.0f} {p_roll:>9.0f} {p_wheel:>10.0f} {wh_per_km:>14.1f}")


def print_car(car: CarConfig) -> None:
    print(
        f"Car: {car.name}, {car.mass_kg:.0f} kg, CdA {car.cda_m2}, Crr {car.crr}; "
        f"sun {GHI:.0f} W/m^2 on the array, air {TEMP_C:.0f} C"
    )


def compare_speeds(car: CarConfig, speeds_kmh: list[float]) -> None:
    """Run all segments at each constant speed, then compare the totals."""
    print_car(car)

    n = len(speeds_kmh)
    times = []
    outs = []
    ins = []
    batteries = []
    for k in range(n):
        v_ms = speeds_kmh[k] / 3.6
        t, out, sun, battery = run(car, f"Constant {speeds_kmh[k]:g} km/h", [v_ms] * len(SEGMENTS))
        times.append(t)
        outs.append(out)
        ins.append(sun)
        batteries.append(battery)

    total_km = 0.0
    for s in SEGMENTS:
        total_km += s.length_m / 1000

    print(f"\nSummary over {total_km:.0f} km")
    print("  km/h  time min  drive Wh  sun Wh  battery Wh  drive Wh/km")
    for k in range(n):
        print(
            f"{speeds_kmh[k]:>6g} {times[k] / 60:>9.1f} {outs[k]:>9.1f} {ins[k]:>7.1f} "
            f"{batteries[k]:>11.1f} {outs[k] / total_km:>12.1f}"
        )

    if n >= 2:
        slow = 0
        fast = n - 1
        print(
            f"\n{speeds_kmh[fast]:g} vs {speeds_kmh[slow]:g} km/h: "
            f"time {(times[fast] / times[slow] - 1) * 100:+.1f}%, "
            f"drive energy {(outs[fast] / outs[slow] - 1) * 100:+.1f}%, "
            f"sun {(ins[fast] / ins[slow] - 1) * 100:+.1f}%, "
            f"battery {batteries[slow]:+.1f} -> {batteries[fast]:+.1f} Wh"
        )


def compare_ramp(car: CarConfig) -> None:
    """Same total time, constant speed vs increasing speed."""
    ramp_ms = []
    for v_kmh in RAMP_KMH:
        ramp_ms.append(v_kmh / 3.6)
    v_const = equal_time_speed(SEGMENTS, ramp_ms)

    print_car(car)
    t_c, out_c, in_c, _ = run(
        car, f"A) constant {v_const * 3.6:.1f} km/h (same total time as B)", [v_const] * 5
    )
    t_r, out_r, in_r, _ = run(car, f"B) increasing speed {RAMP_KMH[0]} -> {RAMP_KMH[-1]} km/h", ramp_ms)

    print(f"\nSame time ({t_c:.0f} s vs {t_r:.0f} s), so about the same sun ({in_c:.1f} vs {in_r:.1f} Wh;")
    print("the array runs a little cooler where the car is faster).")
    print(
        f"Increasing speed takes {out_r - out_c:+.1f} Wh more to drive ({(out_r / out_c - 1) * 100:+.1f}%)."
    )

    cube_table(car)


def main() -> None:
    car = CarConfig.from_yaml()
    args = sys.argv[1:]

    if "--ramp" in args:
        compare_ramp(car)
        return

    speeds = [80.0, 100.0]
    if len(args) > 0:
        speeds = []
        for arg in args:
            speeds.append(float(arg))

    for v in speeds:
        if v <= 0 or v > car.max_speed_kmh:
            sys.exit(f"speed {v:g} km/h is outside 0 .. {car.max_speed_kmh:g} km/h (the car's maximum)")

    compare_speeds(car, speeds)


if __name__ == "__main__":
    main()
