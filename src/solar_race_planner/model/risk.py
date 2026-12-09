# Risk mode: plan on P50, protect P10 (MOD-08)
# A plan that only works if the forecast is right is risky. The plan is made on the forecast (the
# median day); this drives the same speeds and stops again on a pessimistic day (P10 sun, P90
# headwind) and an optimistic one (P90 sun, P10 headwind):
#   - safe_under_p10: the SoC stays at or above the car's floor on the pessimistic day;
#   - first_unsafe_km: where it first goes below (None when safe);
#   - the SoC band for the UI: soc_p10 .. soc_p90 around the planned soc. Below 0 the battery
#     would be flat: the energy missing, as in MOD-07's check.
#
# The optional re-plan: for a plan that is safe under P10, plan on the pessimistic day itself,
#   plan_until_consistent(car, segments, weather_p10, ...)    (MOD-07)
# rather than on the P50 day with a higher floor. On a whole race the shortfall adds up day after day
# (on the demo route 8 % less sun and 1 m/s more headwind come to more than the whole battery), so
# no floor gets there; and a plan that survives the P10 day is a plan the optimiser could pick on
# that day, so the one it picks there is at least as fast.
#
# A conservative bound: the P10 is taken at every point and every hour at once. A real day is
# cloudier than its median in some places and sunnier in others, so a day as bad as this one
# everywhere comes at most 1 day in 10, and far less often. A plan marked unsafe is not a plan that
# will fail; it is a plan with no margin if the whole day goes badly.
#
# The quantiles come from the ensemble next to the forecast (forecast.parquet v3, WX-04).
# quantile_forecast() puts them in the forecast's own columns, so WX-06 interpolates them as it does
# the forecast (the GHI as an hourly mean) and the check (MOD-07) reads them as it reads the forecast.

from collections.abc import Mapping
from dataclasses import dataclass

import numpy as np
import pandas as pd

from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.forecast_loop import check_plan
from solar_race_planner.model.optimiser import Plan
from solar_race_planner.model.race_rules import RaceRules

# side -> (GHI quantile, which edge of it and the forecast, headwind quantile, which edge)
SIDES = {
    "p10": ("ghi_p10", np.fmin, "headwind_p90", np.fmax),  # less sun, more headwind
    "p90": ("ghi_p90", np.fmax, "headwind_p10", np.fmin),  # more sun, less headwind
}
# The band, one row per segment: the SoC at its end on the median, pessimistic and optimistic day
BAND_COLUMNS = ["segment_id", "km_end", "soc", "soc_p10", "soc_p90"]


@dataclass(frozen=True)
class RiskResult:
    band: pd.DataFrame  # BAND_COLUMNS
    safe_under_p10: bool  # the SoC stays at or above the car's floor on the pessimistic day
    first_unsafe_km: float | None  # the end of the first segment below the floor; None when safe


def quantile_forecast(forecast: pd.DataFrame, headings: Mapping[str, float], side: str) -> pd.DataFrame:
    # The forecast as it would read on the pessimistic ("p10") or optimistic ("p90") day, in the
    # forecast's columns: for SegmentWeather (WX-06) like the forecast itself.
    #
    # forecast: forecast.parquet v3 rows (ghi_p*, headwind_p* from the ensemble, WX-04);
    # headings: travel direction per point_id, degrees (ingest.open_meteo_ensemble.point_headings),
    #           the direction the ensemble's headwind is measured along.
    #
    # Sun: the GHI quantile, but never past the forecast (np.fmin / np.fmax): the ensemble is coarser
    # than the forecast and can disagree, and the P10 day must not be sunnier than the plan's. Where
    # the ensemble has no value (beyond its range, a model without one) this keeps the forecast: no
    # spread there. DNI and DHI scale with the GHI, so the array gets the same share of the forecast's
    # light whatever its split; where the forecast has no sun but the P90 has some (dawn), it is diffuse.
    # Wind: the headwind quantile replaces the forecast's wind along the road (same edge rule); its
    # wind across the road is kept. The two give the speed and direction the energy model takes.
    if side not in SIDES:
        raise ValueError(f"side must be p10 or p90, got {side!r}")
    ghi_name, sun_edge, wind_name, wind_edge = SIDES[side]
    if forecast.reindex(columns=[ghi_name, wind_name]).isna().all(axis=None):
        raise ValueError(
            f"the forecast has no ensemble {ghi_name} / {wind_name} (forecast.parquet v3, WX-04)"
        )
    heading = forecast.point_id.astype(str).map(headings)
    if heading.isna().any():
        missing = sorted(set(forecast.point_id.astype(str)[heading.isna()]))
        raise ValueError(f"no heading for forecast points {missing[:5]}")

    ghi = sun_edge(forecast.shortwave_radiation, forecast[ghi_name])
    angle = np.radians(forecast.wind_direction_10m - heading)
    along = wind_edge(forecast.wind_speed_10m * np.cos(angle), forecast[wind_name])  # + against the car
    across = forecast.wind_speed_10m * np.sin(angle)
    out = forecast.assign(
        shortwave_radiation=ghi,
        wind_speed_10m=np.hypot(along, across),
        wind_direction_10m=(heading + np.degrees(np.arctan2(across, along))) % 360,
    )
    if {"direct_normal_irradiance", "diffuse_radiation"} <= set(forecast.columns):
        sun = forecast.shortwave_radiation > 0
        share = (ghi / forecast.shortwave_radiation).where(sun, 0.0)
        out["direct_normal_irradiance"] = forecast.direct_normal_irradiance * share
        out["diffuse_radiation"] = (forecast.diffuse_radiation * share).where(sun, ghi)
    return out


def check_risk(
    car: CarConfig,
    segments: pd.DataFrame,
    weather,
    rules: RaceRules,
    plan: Plan,
    start_soc: float = 1.0,
    *,
    weather_p10,
    weather_p90,
) -> RiskResult:
    # Drive the plan on the median (weather), pessimistic and optimistic day (MOD-07's check), and
    # mark it unsafe where the pessimistic day takes the SoC below the car's floor
    def soc(day) -> np.ndarray:
        return check_plan(car, segments, day, rules, plan, start_soc).soc.to_numpy()

    band = pd.DataFrame(
        {
            "segment_id": plan.segments.segment_id.to_numpy(),
            "km_end": plan.segments.km_end.to_numpy(dtype=float),
            "soc": soc(weather),
            "soc_p10": soc(weather_p10),
            "soc_p90": soc(weather_p90),
        }
    )
    below = band.soc_p10.to_numpy() < car.battery.min_soc - 1e-9
    first = float(band.km_end.iloc[int(below.argmax())]) if below.any() else None
    return RiskResult(band, safe_under_p10=first is None, first_unsafe_km=first)
