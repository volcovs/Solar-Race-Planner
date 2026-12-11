# Risk mode: plan on P50, protect P10, written before the code.
#
# The car, road, rules and weather of test_optimiser.py (no losses, flat, no wind), so each expected
# value can be worked out by hand:
#   90 km/h: 13.36 Wh/km, 100 m in 4 s;   60 km/h: 7.45 Wh/km, 100 m in 6 s
#   with DNI 0 and DHI = GHI a flat array gets the GHI, and gives GHI * 4 m^2 * 25 % (500 -> 500 W)
# The P50 day has 500 W/m^2 all day, the P10 day none (overcast), the P90 day 1000 W/m^2.

import math

import numpy as np
import pandas as pd
import pytest
from test_optimiser import SameWeather, at, make_car, race_rules, road, wh_per_km  # same test car

from solar_race_planner.ingest.interpolate import SegmentWeather
from solar_race_planner.model.forecast_loop import plan_until_consistent
from solar_race_planner.model.optimiser import optimise
from solar_race_planner.model.risk import check_risk, quantile_forecast

pytest.importorskip("pvlib")

P50, P10, P90 = SameWeather(ghi_w_m2=500), SameWeather(ghi_w_m2=0), SameWeather(ghi_w_m2=1000)
ONE_STAGE = {"stage_km": 20.0}  # 20 km as one stage: one speed for the whole road
NORTH = {"a": 0.0}  # forecast point "a" serves a road heading north


def forecast_rows(**columns) -> pd.DataFrame:
    # Hourly forecast rows at point "a", with these deterministic values unless given:
    # GHI 600 W/m^2 and 4 m/s from the east (all crosswind for a car heading north)
    n = max((len(v) for v in columns.values()), default=1)
    base = {
        "point_id": ["a"] * n,
        "time_utc": pd.date_range("2025-08-24T01:00", periods=n, freq="h", tz="UTC"),
        "step_minutes": [60] * n,
        "model": ["ecmwf_ifs"] * n,
        "shortwave_radiation": [600.0] * n,
        "direct_normal_irradiance": [500.0] * n,
        "diffuse_radiation": [200.0] * n,
        "temperature_2m": [25.0] * n,
        "wind_speed_10m": [4.0] * n,
        "wind_direction_10m": [90.0] * n,
    }
    return pd.DataFrame({**base, **columns})


# ---------------------------------------------------------------- the quantile forecast


def test_the_pessimistic_sun_is_the_p10_but_never_sunnier_than_the_forecast():
    # The forecast: GHI 600 W/m^2, split into DNI 500 and DHI 200.
    # P10 300, below it: the P10, with DNI and DHI scaled by 300 / 600, so the array gets half the light.
    # P10 700, above it (the ensemble is coarser and can disagree): the forecast, so the P10 day is
    # never sunnier than the plan's. No P10 (the ensemble does not reach that hour): the forecast.
    # The P90 side the other way round; where the forecast has no sun and the P90 has some (dawn),
    # that light is all diffuse.
    forecast = forecast_rows(
        shortwave_radiation=[600.0, 600.0, 600.0, 0.0],
        direct_normal_irradiance=[500.0, 500.0, 500.0, 0.0],
        diffuse_radiation=[200.0, 200.0, 200.0, 0.0],
        ghi_p10=[300.0, 700.0, np.nan, 0.0],
        ghi_p90=[900.0, 500.0, np.nan, 50.0],
        headwind_p10=[0.0, 0.0, np.nan, 0.0],
        headwind_p90=[0.0, 0.0, np.nan, 0.0],
    )
    low, high = quantile_forecast(forecast, NORTH, "p10"), quantile_forecast(forecast, NORTH, "p90")

    assert low.shortwave_radiation.tolist() == pytest.approx([300.0, 600.0, 600.0, 0.0])
    assert low.direct_normal_irradiance.tolist() == pytest.approx([250.0, 500.0, 500.0, 0.0])
    assert low.diffuse_radiation.tolist() == pytest.approx([100.0, 200.0, 200.0, 0.0])
    assert high.shortwave_radiation.tolist() == pytest.approx([900.0, 600.0, 600.0, 50.0])
    assert high.direct_normal_irradiance.tolist() == pytest.approx([750.0, 500.0, 500.0, 0.0])
    assert high.diffuse_radiation.tolist() == pytest.approx([300.0, 200.0, 200.0, 50.0])


def test_the_quantile_sun_is_an_hourly_mean_like_the_forecasts():
    # Open-Meteo's GHI at 02:00 is the mean over 01:00-02:00, so `interpolate` reads it at 01:30. The P10
    # takes the forecast's place, so it is read the same way: at 01:30 it is the 02:00 value, 300
    # (read as an instant at 02:00 it would be 200).
    forecast = forecast_rows(
        ghi_p10=[100.0, 300.0], ghi_p90=[800.0, 800.0], headwind_p10=[0.0, 0.0], headwind_p90=[0.0, 0.0]
    )
    points = pd.DataFrame({"point_id": ["a"], "km": [0.0]})
    segments = pd.DataFrame({"segment_id": [0], "km_start": [0.0], "km_end": [0.1]})
    weather = SegmentWeather(quantile_forecast(forecast, NORTH, "p10"), points, segments)

    rows = weather.interpolate([0], [pd.Timestamp("2025-08-24T01:30", tz="UTC")])
    assert rows.shortwave_radiation.iloc[0] == pytest.approx(300.0)


def test_the_pessimistic_wind_has_the_p90_headwind_and_keeps_the_crosswind():
    # The forecast: 4 m/s from the east, so no headwind and 4 m/s across for a car heading north.
    # P90 headwind 3 m/s: 3 against and 4 across = 5 m/s from atan2(4, 3) = 53.13°.
    # P10 headwind -2 m/s (behind the car): -2 and 4 = sqrt(20) = 4.47 m/s from atan2(4, -2) = 116.57°.
    forecast = forecast_rows(ghi_p10=[600.0], ghi_p90=[600.0], headwind_p10=[-2.0], headwind_p90=[3.0])
    low, high = quantile_forecast(forecast, NORTH, "p10"), quantile_forecast(forecast, NORTH, "p90")

    assert low.wind_speed_10m.iloc[0] == pytest.approx(5.0)
    assert low.wind_direction_10m.iloc[0] == pytest.approx(math.degrees(math.atan2(4, 3)))
    assert high.wind_speed_10m.iloc[0] == pytest.approx(math.sqrt(20))
    assert high.wind_direction_10m.iloc[0] == pytest.approx(math.degrees(math.atan2(4, -2)))


def test_a_forecast_headwind_stronger_than_the_p90_is_kept():
    # 6 m/s from the north, straight against the car; the P90 says 3, so the pessimistic side keeps
    # the forecast's 6. The optimistic side takes the P10's 1.
    forecast = forecast_rows(
        wind_speed_10m=[6.0],
        wind_direction_10m=[0.0],
        ghi_p10=[600.0],
        ghi_p90=[600.0],
        headwind_p10=[1.0],
        headwind_p90=[3.0],
    )
    low, high = quantile_forecast(forecast, NORTH, "p10"), quantile_forecast(forecast, NORTH, "p90")

    assert (low.wind_speed_10m.iloc[0], low.wind_direction_10m.iloc[0]) == pytest.approx((6.0, 0.0))
    assert (high.wind_speed_10m.iloc[0], high.wind_direction_10m.iloc[0]) == pytest.approx((1.0, 0.0))


def test_without_ensemble_quantiles_or_headings_it_refuses():
    with pytest.raises(ValueError, match="ensemble"):  # a v2 forecast: no quantile columns
        quantile_forecast(forecast_rows(), NORTH, "p10")
    none = forecast_rows(ghi_p10=[np.nan], ghi_p90=[np.nan], headwind_p10=[np.nan], headwind_p90=[np.nan])
    with pytest.raises(ValueError, match="ensemble"):  # a model without an ensemble
        quantile_forecast(none, NORTH, "p10")
    some = forecast_rows(ghi_p10=[300.0], ghi_p90=[900.0], headwind_p10=[0.0], headwind_p90=[0.0])
    with pytest.raises(ValueError, match="heading"):
        quantile_forecast(some, {}, "p10")
    with pytest.raises(ValueError, match="p10 or p90"):
        quantile_forecast(some, NORTH, "p50")


# ---------------------------------------------------------------- the check


def test_a_plan_that_survives_an_overcast_day_is_safe():
    # From a full 1000 Wh battery at 90 km/h: even with no sun the 20 km take 267.2 Wh, to 73.3 %.
    car, rules = make_car(capacity_wh=1000.0), race_rules(20.0)
    plan = optimise(car, road(20.0), P50, rules, at("08:00"), speeds_kmh=[90])
    risk = check_risk(car, road(20.0), P50, rules, plan, weather_p10=P10, weather_p90=P90)

    assert risk.safe_under_p10
    assert risk.first_unsafe_km is None
    assert risk.band.soc_p10.iloc[-1] == pytest.approx(1 - 20 * wh_per_km(90) / 1000)


def test_a_plan_that_runs_flat_on_an_overcast_day_is_unsafe_from_km_15():
    # From 30 % at 90 km/h. On the P50 day the 20 km take 267.2 - 111.1 Wh, to 14.4 %: above the
    # 10 % floor. With no sun each 100 m takes 1.336 Wh and the floor is 200 Wh away: crossed in the
    # 150th segment (200 / 1.336 = 149.7), which ends at km 15.0. On the P90 day: to 25.5 %.
    car, rules = make_car(capacity_wh=1000.0), race_rules(20.0)
    plan = optimise(car, road(20.0), P50, rules, at("08:00"), start_soc=0.3, speeds_kmh=[90])
    risk = check_risk(car, road(20.0), P50, rules, plan, start_soc=0.3, weather_p10=P10, weather_p90=P90)

    assert not risk.safe_under_p10
    assert risk.first_unsafe_km == pytest.approx(15.0)
    band = risk.band
    assert band.columns.tolist() == ["segment_id", "km_end", "soc", "soc_p10", "soc_p90"]
    end = band.iloc[-1]
    assert end.soc == pytest.approx(0.3 - (20 * wh_per_km(90) - 500 * 800 / 3600) / 1000)
    assert end.soc_p10 == pytest.approx(0.3 - 20 * wh_per_km(90) / 1000)
    assert end.soc_p90 == pytest.approx(0.3 - (20 * wh_per_km(90) - 1000 * 800 / 3600) / 1000)
    assert (band.soc_p10 <= band.soc).all() and (band.soc <= band.soc_p90).all()


def test_the_plan_made_on_the_overcast_day_survives_it():
    # The optional re-plan: plan on the P10 day itself (no new code: the forecast loop on that day).
    # From 30 % with 60 or 90 km/h: 90 would end at 30 % - 26.7 % = 3.3 %, below the floor, so 60:
    # 149.0 Wh, to 15.1 %. On the P50 day the same plan gains 500 W x 1200 s - 149.0 Wh = 17.7 Wh.
    car, rules = make_car(capacity_wh=1000.0), race_rules(20.0)
    safe = plan_until_consistent(
        car, road(20.0), P10, rules, at("08:00"), 0.3, speeds_kmh=[60, 90], **ONE_STAGE
    )
    risk = check_risk(car, road(20.0), P50, rules, safe.plan, 0.3, weather_p10=P10, weather_p90=P90)

    assert (safe.plan.segments.speed_kmh == 60).all()
    assert risk.safe_under_p10
    assert risk.band.soc_p10.iloc[-1] == pytest.approx(0.3 - 20 * wh_per_km(60) / 1000)
    assert risk.band.soc.iloc[-1] == pytest.approx(0.3 + (500 * 1200 / 3600 - 20 * wh_per_km(60)) / 1000)
