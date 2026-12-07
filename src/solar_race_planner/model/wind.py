# Wind at the car (MOD-03)
# The forecast gives wind at 10 m; the car feels it at about 1 m.
# Scale the speed with the log wind profile, then split it into headwind and crosswind along the route.
#
# Conventions (as in docs/data-contracts.md):
#   wind_from_deg: where the wind blows FROM (0 = from the north), meteorological
#   heading_deg:   where the car drives TO (0 = north, 90 = east)
#   headwind:      + against the car, - behind it (what model.py expects as headwind_ms)
#   crosswind:     + from the car's right, - from its left
#
# Where the inputs come from:
#   speed_10m_ms  <- forecast, column wind_speed_10m     (ingest/open_meteo.py)
#   wind_from_deg <- forecast, column wind_direction_10m (ingest/open_meteo.py)
#   heading_deg   <- segments.parquet, column heading_deg (DAT-02, ingest/segments.py)
#   z0_m          <- roughness per segment (DAT-05, ingest/roughness.py)
#   height_m      <- car height; default below, later from the car profile

import math
from collections.abc import Mapping

import numpy as np
from numpy.typing import ArrayLike

FORECAST_HEIGHT_M = 10.0  # Open-Meteo always gives wind at 10 m (wind_speed_10m)
CAR_HEIGHT_M = 1.0  # roughly where a solar car feels the wind
MIN_Z0_M = 1e-4  # smoother than open water is not physical
MAX_Z0_FRACTION = 0.5  # cap z0 at half the height, so ln(height / z0) stays positive
DEFAULT_Z0_M = 0.03  # open grassland fallback when no valid land-cover pixels exist

# ESA WorldCover 10 m (v200, 2021) class code -> (label, aerodynamic roughness length z0 in m).
# Literature sources:
# - Wieringa, J. (1992), "Updating the Davenport roughness classification",
#   J. Wind Eng. Ind. Aerodyn. 41-44, 357-368; Wieringa, J. (1993),
#   "Representative roughness parameters for homogeneous terrain", Boundary-Layer Meteorol. 63, 323-363.
# - World Meteorological Organization (WMO), Guide to Instruments and Methods of Observation
#   (WMO-No. 8), Part I, Ch. 5 (Davenport roughness classification).
WORLDCOVER_CLASSES: dict[int, tuple[str, float]] = {
    10: ("Tree cover", 0.8),  # closed / open trees (0.5-1.0 m)
    20: ("Shrubland", 0.1),  # scrub / low bushes
    30: ("Grassland", 0.03),  # open flat grass
    40: ("Cropland", 0.1),  # mature agricultural crops
    50: ("Built-up", 0.8),  # suburban / buildings (0.5-1.0 m)
    60: ("Bare / sparse vegetation", 0.005),  # bare soil / sand / desert pavement
    70: ("Snow and ice", 0.001),  # smooth snow / ice
    80: ("Permanent water", 0.0002),  # calm open water
    90: ("Herbaceous wetland", 0.03),  # marsh / wetland grass
    95: ("Mangroves", 0.8),  # coastal trees (0.5-1.0 m)
    100: ("Moss and lichen", 0.01),  # very low ground cover
}
WORLDCOVER_Z0_M: dict[int, float] = {code: z0 for code, (_, z0) in WORLDCOVER_CLASSES.items()}
WORLDCOVER_CLASS_NAMES: dict[int, str] = {code: name for code, (name, _) in WORLDCOVER_CLASSES.items()}


def _valid_worldcover_weights(class_counts: Mapping[int | str, float]) -> dict[int, float]:
    """Keep positive weights for known ESA WorldCover class codes (handles string keys from JSON/GEE)."""
    weights: dict[int, float] = {}
    for raw_code, raw_weight in class_counts.items():
        try:
            code = int(raw_code)
            weight = float(raw_weight)
        except (TypeError, ValueError):
            continue
        if code in WORLDCOVER_Z0_M and math.isfinite(weight) and weight > 0:
            weights[code] = weights.get(code, 0.0) + weight
    return weights


def z0_from_class_mix(class_counts: Mapping[int | str, float]) -> float:
    """Aggregate a WorldCover pixel/area mix to a segment z0 (m) using a weighted log-average."""
    weights = _valid_worldcover_weights(class_counts)
    total = sum(weights.values())
    if total <= 0:
        raise ValueError("class_counts contains no positive weights for known WorldCover classes")
    mean_log_z0 = sum(w * math.log(WORLDCOVER_Z0_M[code]) for code, w in weights.items()) / total
    return math.exp(mean_log_z0)


def dominant_worldcover_class(class_counts: Mapping[int | str, float]) -> int | None:
    """Return the WorldCover class code with the largest weight, or None if none are valid."""
    weights = _valid_worldcover_weights(class_counts)
    if not weights:
        return None
    # Deterministic tie-break on smallest class code when weights are equal.
    return max(sorted(weights), key=lambda code: weights[code])


def wind_at_height(speed_10m_ms: ArrayLike, z0_m: ArrayLike, height_m: float = CAR_HEIGHT_M) -> np.ndarray:
    # Wind speed at height_m from the speed at 10 m (log law):
    #   u(h) = u(10) * ln(h / z0) / ln(10 / z0)
    # Rough ground (large z0) slows the wind near the ground more.
    # z0 above half the height (forest, towns) is capped, so the result stays positive.
    #
    # speed_10m_ms: from the forecast (wind_speed_10m), m/s
    # z0_m:         from DAT-05, m
    if height_m <= 0:
        raise ValueError(f"height_m must be positive, got {height_m}")
    speed = np.asarray(speed_10m_ms, dtype=float)
    z0 = np.asarray(z0_m, dtype=float)
    if np.any(z0 <= 0):
        raise ValueError("z0_m must be positive")
    z0 = np.clip(z0, MIN_Z0_M, MAX_Z0_FRACTION * min(height_m, FORECAST_HEIGHT_M))
    return speed * np.log(height_m / z0) / np.log(FORECAST_HEIGHT_M / z0)


def headwind_crosswind(
    speed_ms: ArrayLike, wind_from_deg: ArrayLike, heading_deg: ArrayLike
) -> tuple[np.ndarray, np.ndarray]:
    # Split a wind speed into (headwind, crosswind) relative to the car's heading.
    # A wind from 180 blows towards the north, so for a car driving south (heading 180)
    # it is all headwind.
    #
    # speed_ms:      wind at car height (from wind_at_height), m/s
    # wind_from_deg: from the forecast (wind_direction_10m), degrees
    # heading_deg:   from segments.parquet (DAT-02), degrees
    angle = np.radians(np.asarray(wind_from_deg, dtype=float) - np.asarray(heading_deg, dtype=float))
    speed = np.asarray(speed_ms, dtype=float)
    return speed * np.cos(angle), speed * np.sin(angle)


def car_wind(
    speed_10m_ms: ArrayLike,  # forecast: wind_speed_10m
    wind_from_deg: ArrayLike,  # forecast: wind_direction_10m
    z0_m: ArrayLike,  # DAT-05: roughness per segment
    heading_deg: ArrayLike,  # DAT-02: segments.parquet heading_deg
    height_m: float = CAR_HEIGHT_M,
) -> tuple[np.ndarray, np.ndarray]:
    # Forecast wind at 10 m + z0 + heading -> (headwind, crosswind) at car height, m/s.
    # The headwind goes to the energy model (model.py) as headwind_ms;
    # the crosswind is kept for yaw drag later and not used in the MVP.
    return headwind_crosswind(wind_at_height(speed_10m_ms, z0_m, height_m), wind_from_deg, heading_deg)
