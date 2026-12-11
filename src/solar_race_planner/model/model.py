# Per-segment energy model
# For each segment at a speed: the power the car needs (drag with the headwind, rolling, climbing,
# through the drivetrain), the power the solar array gives (pvlib: sun position, irradiance on the
# array, cell temperature), and what is left for the battery: (P_in - P_out) x time, through its charge
# or discharge efficiency.
#
# Every function takes numbers or numpy arrays (one value per segment) and broadcasts them, so a whole
# route, or a grid of segments x speeds, is one call.
#
# Conventions:
#   headwind_ms      wind along the route at car height, + against the car (model/wind.py)
#   crosswind_ms     wind across the route at car height; here it only cools the array (no yaw drag yet)
#   grade            rise / run, + uphill
#   out (W, Wh)      what the drivetrain takes from the battery bus; - while it regenerates
#   in (W, Wh)       what the array gives
#   battery (W, Wh)  + charges the battery, - drains it
#
# Where the inputs come from:
#   car                       <- car profile (configs/car.reference.yaml, model/car.py)
#   length_m, lat, lon        <- segments.parquet; length_m = (km_end - km_start) * 1000
#   grade                     <- segments.parquet grade_pct / 100 (ingest/elevation.py)
#   altitude_m                <- not passed yet: 0 (sea-level air)
#   times_utc                 <- when the car is on the segment (simulator, optimiser)
#   ghi, dni, dhi, temp_air_c <- forecast at that time (ingest/open_meteo.py): shortwave_radiation,
#                                direct_normal_irradiance, diffuse_radiation, temperature_2m
#
# pvlib is in the `model` extra (pip install -e ".[model]"); it is imported only where it is used.

from dataclasses import dataclass
from datetime import datetime

import numpy as np
import pandas as pd
from numpy.typing import ArrayLike

from solar_race_planner.model.car import CarConfig

G_M_S2 = 9.81
KELVIN = 273.15
R_DRY_AIR_J_KG_K = 287.05  # specific gas constant of dry air
SEA_LEVEL_PRESSURE_PA = 101_325.0
STC_TEMP_C = 25.0  # cell temperature the array efficiency is rated at

# Faiman cell temperature: T_cell = T_air + POA / (u0 + u1 * air speed over the array).
# pvlib's defaults (u0 25, u1 6.84) are for modules cooled on both faces. A car's array is laminated
# onto the body and loses heat from its top face only, so half of each. Values fitted to a team's
# logged cell temperatures replace these.
ARRAY_U0_W_M2K = 12.5
ARRAY_U1_W_S_M3K = 3.42

# PLACEHOLDER: the most power regenerative braking puts back on a descent (the brakes take the rest).
# It is car-specific, so it belongs in the car profile once the Car page can edit it.
MAX_REGEN_W = 1000.0


@dataclass(frozen=True)
class Energy:
    """Energy over each segment (or stop), one value per segment."""

    time_s: np.ndarray
    out_wh: np.ndarray  # taken by the drivetrain from the battery bus; - = regen gave some back
    in_wh: np.ndarray  # given by the array
    battery_wh: np.ndarray  # change in the battery: + charges, - drains


# ---------------------------------------------------------------- power out


def air_density_kg_m3(
    temp_air_c: ArrayLike, altitude_m: ArrayLike = 0.0, pressure_pa: ArrayLike | None = None
) -> np.ndarray:
    """Dry-air density, kg/m³: pressure / (R × temperature).

    Without a measured pressure, the pressure comes from the altitude (International Standard
    Atmosphere). Sea level at 25 °C: 1.18 kg/m³. Alice Springs (~580 m) at 20 °C: 1.12, about 5 % less
    drag than that.
    """
    if pressure_pa is None:
        altitude = np.asarray(altitude_m, dtype=float)
        pressure_pa = SEA_LEVEL_PRESSURE_PA * (1.0 - 2.25577e-5 * altitude) ** 5.25588
    temp_k = np.asarray(temp_air_c, dtype=float) + KELVIN
    return np.asarray(pressure_pa, dtype=float) / (R_DRY_AIR_J_KG_K * temp_k)


def aero_force_n(car: CarConfig, v_ms: ArrayLike, headwind_ms: ArrayLike, rho_kg_m3: ArrayLike) -> np.ndarray:
    """Drag, N: ½ ρ CdA (v + headwind)², + holding the car back. A tailwind faster than the car pushes
    it (−)."""
    v_air = np.asarray(v_ms, dtype=float) + np.asarray(headwind_ms, dtype=float)
    return 0.5 * np.asarray(rho_kg_m3, dtype=float) * car.cda_m2 * v_air * np.abs(v_air)


def rolling_force_n(car: CarConfig, grade: ArrayLike = 0.0) -> np.ndarray:
    """Rolling resistance, N: Crr m g cos θ, with θ the slope angle (grade = tan θ)."""
    return car.crr * car.mass_kg * G_M_S2 * np.cos(np.arctan(np.asarray(grade, dtype=float)))


def grade_force_n(car: CarConfig, grade: ArrayLike) -> np.ndarray:
    """Gravity along the road, N: m g sin θ; + uphill, − downhill."""
    return car.mass_kg * G_M_S2 * np.sin(np.arctan(np.asarray(grade, dtype=float)))


def wheel_power_w(
    car: CarConfig, v_ms: ArrayLike, headwind_ms: ArrayLike, grade: ArrayLike, rho_kg_m3: ArrayLike
) -> np.ndarray:
    """Power at the wheels to hold speed v, W: (drag + rolling + climbing) × v.

    Negative on a descent steep enough to speed the car up; zero when parked, whatever the wind and slope.
    """
    v = np.asarray(v_ms, dtype=float)
    force = (
        aero_force_n(car, v, headwind_ms, rho_kg_m3) + rolling_force_n(car, grade) + grade_force_n(car, grade)
    )
    return force * v


def drivetrain_power_w(car: CarConfig, wheel_w: ArrayLike, max_regen_w: float = MAX_REGEN_W) -> np.ndarray:
    """Power the drivetrain takes from the battery bus, W: wheel power ÷ drivetrain efficiency.

    On a descent (wheel power < 0) it gives power back instead, wheel power × efficiency, but at most
    `max_regen_w`; the brakes take the rest.
    """
    if max_regen_w < 0:
        raise ValueError(f"max_regen_w must be >= 0, got {max_regen_w}")
    wheel = np.asarray(wheel_w, dtype=float)
    eff = car.drivetrain_eff
    return np.where(wheel >= 0, wheel / eff, np.maximum(wheel * eff, -max_regen_w))


# ---------------------------------------------------------------- power in (pvlib)


def _utc_times(times_utc) -> pd.DatetimeIndex:
    # Naive times are refused: a local clock time read as UTC would move the sun by 9.5 hours.
    if isinstance(times_utc, datetime):  # one time (a pd.Timestamp is a datetime too)
        times_utc = [times_utc]
    times = pd.DatetimeIndex(times_utc)
    if times.tz is None:
        raise ValueError("times must be timezone-aware (UTC); the model never assumes a local clock")
    return times.tz_convert("UTC")


def sun_position(
    times_utc, lat: ArrayLike, lon: ArrayLike, altitude_m: ArrayLike = 0.0
) -> tuple[np.ndarray, np.ndarray]:
    """(apparent zenith, azimuth) of the sun in degrees (pvlib, NREL SPA), one pair per time.

    Azimuth is clockwise from north, like the route headings. lat, lon and altitude_m are one place or
    one per time.
    """
    times = _utc_times(times_utc)
    from pvlib import solarposition

    position = solarposition.get_solarposition(times, lat, lon, altitude=altitude_m)
    return position["apparent_zenith"].to_numpy(), position["azimuth"].to_numpy()


def poa_irradiance_w_m2(
    times_utc,
    lat: ArrayLike,
    lon: ArrayLike,
    ghi_w_m2: ArrayLike,
    dni_w_m2: ArrayLike | None = None,
    dhi_w_m2: ArrayLike | None = None,
    tilt_deg: ArrayLike = 0.0,
    azimuth_deg: ArrayLike = 0.0,
    altitude_m: ArrayLike = 0.0,
) -> np.ndarray:
    """Irradiance on the array, W/m² (pvlib: the sun's position, then transposition with an isotropic sky).

    The array is near-horizontal: tilt_deg from flat, facing azimuth_deg (0 = north). Flat, it gets
    DNI × cos(zenith) + DHI. Without DNI and DHI, GHI is split with pvlib's Erbs model. The irradiances
    must be for `times_utc`: the forecast's are means over the step before their time stamp, so move
    them to the middle of the step first (docs/data-contracts.md).
    """
    if (dni_w_m2 is None) != (dhi_w_m2 is None):
        raise ValueError("give both DNI and DHI, or neither (then GHI is split)")
    times = _utc_times(times_utc)
    from pvlib import irradiance

    zenith, azimuth = sun_position(times, lat, lon, altitude_m)
    ghi = np.asarray(ghi_w_m2, dtype=float)
    if dni_w_m2 is None:
        split = irradiance.erbs(ghi, zenith, times.dayofyear.to_numpy())
        dni, dhi = split["dni"], split["dhi"]
    else:
        dni, dhi = np.asarray(dni_w_m2, dtype=float), np.asarray(dhi_w_m2, dtype=float)
    poa = irradiance.get_total_irradiance(
        surface_tilt=tilt_deg,
        surface_azimuth=azimuth_deg,
        solar_zenith=zenith,
        solar_azimuth=azimuth,
        dni=dni,
        ghi=ghi,
        dhi=dhi,
        model="isotropic",
    )
    return np.asarray(poa["poa_global"], dtype=float)


def cell_temperature_c(
    poa_w_m2: ArrayLike,
    temp_air_c: ArrayLike,
    air_speed_ms: ArrayLike,
    u0: float = ARRAY_U0_W_M2K,
    u1: float = ARRAY_U1_W_S_M3K,
) -> np.ndarray:
    """Cell temperature, °C (pvlib's Faiman model): T_air + POA / (u0 + u1 × air speed over the array).

    On a moving car the air over the array comes mostly from the car's own speed, so driving cools the
    cells: in 800 W/m² and 25 °C air, about 75 °C parked in a 1 m/s breeze, 33 °C at 90 km/h.
    """
    from pvlib import temperature

    return np.asarray(
        temperature.faiman(poa_w_m2, temp_air_c, wind_speed=air_speed_ms, u0=u0, u1=u1), dtype=float
    )


def array_power_w(
    car: CarConfig, poa_w_m2: ArrayLike, temp_cell_c: ArrayLike = STC_TEMP_C
) -> np.ndarray | pd.Series:
    """Power from the array, W: irradiance on it × area × efficiency, corrected by temp_coeff_per_c for
    each °C the cells are above (or below) 25 °C. Never negative; a pandas Series stays a Series."""
    temp_factor = np.clip(1.0 + car.array.temp_coeff_per_c * np.subtract(temp_cell_c, STC_TEMP_C), 0.0, None)
    return np.maximum(poa_w_m2, 0.0) * (car.array.area_m2 * car.array.efficiency) * temp_factor


def solar_energy_wh(
    car: CarConfig, ghi_w_m2: ArrayLike, time_s: float, temp_c: ArrayLike = STC_TEMP_C
) -> np.ndarray | pd.Series:
    """Array energy over `time_s`, Wh, for a flat array with the GHI on it and the cells at temp_c.

    The simple form the AI baselines score (evaluate/baselines.py): no sun position and no cell
    temperature model. The planner uses energy_wh, with poa_irradiance_w_m2 and cell_temperature_c.
    """
    return array_power_w(car, ghi_w_m2, temp_c) * (time_s / 3600.0)


# ---------------------------------------------------------------- battery


def battery_power_w(car: CarConfig, in_w: ArrayLike, out_w: ArrayLike) -> np.ndarray:
    """Power into the battery, W, from P_in − P_out: a surplus charges it (× charge_eff), a shortfall
    drains it (÷ discharge_eff). Array power that goes straight to the motor never passes the battery."""
    net = np.asarray(in_w, dtype=float) - np.asarray(out_w, dtype=float)
    return np.where(net >= 0, net * car.battery.charge_eff, net / car.battery.discharge_eff)


def energy_wh(
    car: CarConfig,
    duration_s: ArrayLike,
    v_ms: ArrayLike,
    poa_w_m2: ArrayLike,
    temp_air_c: ArrayLike,
    *,
    headwind_ms: ArrayLike = 0.0,
    crosswind_ms: ArrayLike = 0.0,
    grade: ArrayLike = 0.0,
    altitude_m: ArrayLike = 0.0,
    max_regen_w: float = MAX_REGEN_W,
) -> Energy:
    """Energy over `duration_s` at a steady speed `v_ms`; v = 0 is a stop, where only the sun counts.

    poa_w_m2:   irradiance on the array (poa_irradiance_w_m2; for a flat array with no sun position, the GHI)
    temp_air_c: air temperature, for the air density and the cell temperature
    """
    v = np.asarray(v_ms, dtype=float)
    duration = np.asarray(duration_s, dtype=float)
    if np.any(v < 0) or np.any(duration < 0):
        raise ValueError("speed and duration must be >= 0")
    headwind = np.asarray(headwind_ms, dtype=float)

    rho = air_density_kg_m3(temp_air_c, altitude_m)
    out_w = drivetrain_power_w(car, wheel_power_w(car, v, headwind, grade, rho), max_regen_w)
    air_over_array_ms = np.hypot(v + headwind, crosswind_ms)  # the car's speed through the air
    temp_cell = cell_temperature_c(poa_w_m2, temp_air_c, air_over_array_ms)
    in_w = array_power_w(car, np.asarray(poa_w_m2, dtype=float), temp_cell)
    battery_w = battery_power_w(car, in_w, out_w)

    hours = duration / 3600.0
    battery_wh = battery_w * hours
    return Energy(
        time_s=np.zeros_like(battery_wh) + duration,
        out_wh=out_w * hours,
        in_wh=in_w * hours,
        battery_wh=battery_wh,
    )


def segment_energy_wh(
    car: CarConfig,
    length_m: ArrayLike,
    v_ms: ArrayLike,
    poa_w_m2: ArrayLike,
    temp_air_c: ArrayLike,
    *,
    headwind_ms: ArrayLike = 0.0,
    crosswind_ms: ArrayLike = 0.0,
    grade: ArrayLike = 0.0,
    altitude_m: ArrayLike = 0.0,
    max_regen_w: float = MAX_REGEN_W,
) -> Energy:
    """Energy to drive each segment at `v_ms` (> 0): energy_wh over the time on it, length / v."""
    v = np.asarray(v_ms, dtype=float)
    if np.any(v <= 0):
        raise ValueError("speed must be > 0 to cover a segment; a stop is energy_wh with v_ms=0")
    return energy_wh(
        car,
        np.asarray(length_m, dtype=float) / v,
        v,
        poa_w_m2,
        temp_air_c,
        headwind_ms=headwind_ms,
        crosswind_ms=crosswind_ms,
        grade=grade,
        altitude_m=altitude_m,
        max_regen_w=max_regen_w,
    )
