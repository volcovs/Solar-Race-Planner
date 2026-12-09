# Constant-speed simulator (MOD-04, walking skeleton)
# Drive a list of segments at one constant speed and follow the battery segment by segment:
# time, energy out (drivetrain), energy in (sun) and state of charge (SoC) after each segment.
# Stops where the SoC would fall below the car's min_soc and reports that km.
#
# Where the inputs come from:
#   car                     <- car profile (configs/car.reference.yaml, model/car.py)
#   segments.length_m       <- segments.parquet: (km_end - km_start) * 1000 (DAT-02)
#   segments.grade          <- rise / run, + uphill (DEM ticket, not built yet: 0 until then)
#   segments.headwind_ms    <- wind at the car, + against it (MOD-03, model/wind.py)
#   ghi_w_m2, temp_c        <- forecast; one value for the whole run in this first version
#                              (ghi = global horizontal irradiance: how strong the sun is, W/m^2;
#                              temp_c = air temperature)
#
# No clock yet, so no sun position: the GHI is taken as the irradiance on the flat array, which is
# what a flat array gets. The energy of every segment comes from model.py (MOD-02) in one call;
# this file only follows the SoC.

from dataclasses import dataclass

import pandas as pd

from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.model import segment_energy_wh

# Defaults when the caller doesn't give a value
DEFAULT_START_SOC = 1.0  # battery full at the start
DEFAULT_GHI_W_M2 = 800.0  # sunny midday in the outback
DEFAULT_TEMP_C = 25.0  # air temperature

SEGMENT_COLUMNS = ["length_m", "grade", "headwind_ms"]  # what the segments table must have
# One row per segment. out_wh: taken by the drivetrain (- = regen); in_wh: from the array;
# battery_wh: change in the battery (+ charges, - drains).
RESULT_COLUMNS = ["km_end", "time_s", "out_wh", "in_wh", "battery_wh", "soc"]


@dataclass(frozen=True)
class SimResult:
    speed_kmh: float
    segments: pd.DataFrame  # one row per segment driven to its end
    finished: bool  # True if the car reached the last segment's end above min_soc
    stop_km: float | None  # where the SoC hit min_soc; None if finished
    time_s: float  # driving time until the finish or the stop
    final_soc: float  # SoC at the finish, or min_soc at the stop


def simulate_constant_speed(
    car: CarConfig,
    segments: pd.DataFrame,
    speed_kmh: float,
    start_soc: float = DEFAULT_START_SOC,
    ghi_w_m2: float = DEFAULT_GHI_W_M2,
    temp_c: float = DEFAULT_TEMP_C,
) -> SimResult:
    # segments: columns length_m, grade, headwind_ms, in driving order
    # speed_kmh: one speed for the whole run, 0 < speed <= car.max_speed_kmh
    # start_soc: battery at the start, min_soc..1
    missing = [c for c in SEGMENT_COLUMNS if c not in segments.columns]
    if missing:
        raise ValueError(f"segments is missing columns: {missing}")
    # A missing value (NaN) must not slip through: min(1.0, NaN) is 1.0 and NaN < min_soc is False,
    # so one NaN would refill the battery and the run would count as finished. The caller decides
    # what a gap means (e.g. fill missing wind with 0) before calling.
    gaps = [c for c in SEGMENT_COLUMNS if segments[c].isna().any()]
    if gaps:
        raise ValueError(f"segments has missing values (NaN) in: {gaps}")
    if pd.isna(ghi_w_m2) or pd.isna(temp_c):
        raise ValueError("ghi_w_m2 and temp_c must not be NaN")
    if not 0 < speed_kmh <= car.max_speed_kmh:
        raise ValueError(f"speed {speed_kmh} km/h is outside 0 .. {car.max_speed_kmh} km/h")
    if not car.battery.min_soc <= start_soc <= 1:
        raise ValueError(f"start_soc {start_soc} is outside {car.battery.min_soc} .. 1")

    lengths_m = segments["length_m"].to_numpy(dtype=float)
    energy = segment_energy_wh(
        car,
        lengths_m,
        speed_kmh / 3.6,
        poa_w_m2=ghi_w_m2,
        temp_air_c=temp_c,
        headwind_ms=segments["headwind_ms"].to_numpy(dtype=float),
        grade=segments["grade"].to_numpy(dtype=float),
    )
    capacity_wh = car.battery.capacity_wh
    min_soc = car.battery.min_soc

    rows = []
    km = 0.0
    time_s = 0.0
    soc = start_soc
    for i, length_m in enumerate(lengths_m):
        t = float(energy.time_s[i])
        battery_wh = float(energy.battery_wh[i])  # + charges, - drains
        soc_after = min(1.0, soc + battery_wh / capacity_wh)  # a full battery takes no more

        if soc_after < min_soc:
            # The battery hits the floor inside this segment. At constant speed the drain is
            # even along the segment, so the stop is where the drain reaches the floor.
            fraction = (soc - min_soc) / (soc - soc_after)
            return SimResult(
                speed_kmh=speed_kmh,
                segments=pd.DataFrame(rows, columns=RESULT_COLUMNS),
                finished=False,
                stop_km=km + fraction * length_m / 1000,
                time_s=time_s + fraction * t,
                final_soc=min_soc,
            )

        km += length_m / 1000
        time_s += t
        soc = soc_after
        rows.append(
            {
                "km_end": km,
                "time_s": time_s,  # since the start
                "out_wh": float(energy.out_wh[i]),
                "in_wh": float(energy.in_wh[i]),
                "battery_wh": battery_wh,
                "soc": soc,
            }
        )

    return SimResult(
        speed_kmh=speed_kmh,
        segments=pd.DataFrame(rows, columns=RESULT_COLUMNS),
        finished=True,
        stop_km=None,
        time_s=time_s,
        final_soc=soc,
    )


def compare_speeds(
    car: CarConfig,
    segments: pd.DataFrame,
    speeds_kmh: list[float],
    start_soc: float = DEFAULT_START_SOC,
    ghi_w_m2: float = DEFAULT_GHI_W_M2,
    temp_c: float = DEFAULT_TEMP_C,
) -> pd.DataFrame:
    # Run the same segments at each speed; one summary row per speed.
    rows = []
    for speed in speeds_kmh:
        r = simulate_constant_speed(car, segments, speed, start_soc, ghi_w_m2, temp_c)
        rows.append(
            {
                "speed_kmh": speed,
                "finished": r.finished,
                "stop_km": r.stop_km,
                "time_min": r.time_s / 60,
                "final_soc": r.final_soc,
            }
        )
    return pd.DataFrame(rows)
