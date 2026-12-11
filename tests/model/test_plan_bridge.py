# The bridge between the backend's planner and the MOD modules, written before the code.
#
# In: the route, the race rules and the forecast as the backend stores them (route_segments,
# weather_forecasts) become the optimiser's segments, race rules and segment weather.
# Out: an optimiser plan becomes the series the API answers with (one value per km point).
# Each expected value is worked out by hand.

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import yaml

from solar_race_planner.model.optimiser import STOP_COLUMNS, Plan
from solar_race_planner.model.plan_bridge import (
    ClearSky,
    FillWithClearSky,
    ShiftedClouds,
    band_forecasts,
    clear_sky_w_m2,
    forecast_table,
    moving_kmh,
    plan_series,
    race_days,
    race_rules_for,
    route_segments,
)
from solar_race_planner.model.planner import Route, RoutePoint, clear_sky_ghi
from solar_race_planner.model.race_rules import Place, RaceRules

ROOT = Path(__file__).parents[2]
T0 = datetime(2025, 8, 24, 0, 0, tzinfo=UTC)  # 09:30 in Darwin


def rules_for(finish_km: float, stops=(), border_km: float | None = None) -> RaceRules:
    # The BWSC rules on a short route; with border_km, a second clock from there
    clock = [{"region": "North", "timezone": "Australia/Darwin"}]
    if border_km is not None:
        clock = [
            {"region": "North", "until_km": border_km, "timezone": "Australia/Darwin"},
            {"region": "South", "timezone": "Australia/Adelaide"},
        ]
    return RaceRules.from_config(
        {
            "driving_window": ["08:00", "17:00"],
            "end_of_day": {"allowance_minutes": 10, "penalty_within": 1, "penalty_beyond": 2},
            "control_stop_minutes": 30,
            "static_charging_windows": [["06:15", "08:00"], ["17:00", "19:15"]],
            "clock": clock,
            "control_stops": [{"name": name, "km": km} for name, km in stops],
            "route": {"start": {"name": "Start", "km": 0}, "finish": {"name": "Finish", "km": finish_km}},
        }
    )


def four_km_route(stop_km: float = 1.4) -> Route:
    # Points every km with their own speed limit and heading; the road ends at km 3.5
    points = [
        RoutePoint(km=float(k), lat=-15.0 - k / 100, lon=133.0, grade=k / 100, heading_deg=170.0 + k,
                   speed_limit_kmh=100.0 - 10 * k)
        for k in range(4)
    ]  # fmt: skip
    return Route(points=points, end_km=3.5, stops=[("Mid", stop_km)], source="test")


# ---------------------------------------------------------------- the route


def test_the_route_is_cut_at_every_km_and_where_the_rules_must_be_asked():
    # Points at km 0, 1, 2, 3; a stop at 1.4 and a clock border at 2.5 become edges too, so the
    # optimiser can stop exactly there. Each segment has the road of the point it starts after.
    rules = rules_for(3.5, [("Mid", 1.4)], border_km=2.5)
    segments = route_segments(four_km_route(), rules)

    assert segments.km_start.tolist() == [0.0, 1.0, 1.4, 2.0, 2.5, 3.0]
    assert segments.km_end.tolist() == [1.0, 1.4, 2.0, 2.5, 3.0, 3.5]
    assert segments.segment_id.tolist() == [0, 1, 2, 3, 4, 5]
    assert segments.speed_limit_kmh.tolist() == [100.0, 90.0, 90.0, 80.0, 80.0, 70.0]
    assert segments.heading_deg.tolist() == [170.0, 171.0, 171.0, 172.0, 172.0, 173.0]
    assert segments.grade.tolist() == pytest.approx([0.0, 0.01, 0.01, 0.02, 0.02, 0.03])


def test_a_replan_starts_where_the_car_is_and_a_stop_a_metre_from_a_km_moves_it():
    # From km 1.7: the stop behind is not an edge. A stop at 2.0005 replaces the edge at km 2 (no
    # 0.5 m segment), so the rules are asked exactly at the stop.
    behind = route_segments(four_km_route(), rules_for(3.5, [("Mid", 1.4)]), start_km=1.7)
    assert behind.km_start.tolist() == [1.7, 2.0, 3.0]
    assert behind.km_end.tolist() == [2.0, 3.0, 3.5]
    assert behind.speed_limit_kmh.tolist() == [90.0, 80.0, 70.0]

    near = route_segments(four_km_route(2.0005), rules_for(3.5, [("Mid", 2.0005)]))
    assert near.km_start.tolist() == [0.0, 1.0, 2.0005, 3.0]


def test_the_rules_are_the_race_configs_with_the_routes_stops_and_finish():
    # The stops where the route has them (on the route's km, once each), the finish at the route's end;
    # the rest (driving window, clocks, charging) from the config.
    config = yaml.safe_load((ROOT / "configs/race.bwsc.yaml").read_text(encoding="utf-8"))
    route = Route(
        points=[RoutePoint(0.0, -12.5, 130.8, 0.0, 180.0, 110.0)],
        end_km=700.0,
        stops=[("Katherine", 320.5), ("Katherine", 320.6), ("Dunmarra", 629.0)],
        source="test",
    )
    rules = race_rules_for(config, route)

    assert rules.stops == (Place("Katherine", 320.5), Place("Dunmarra", 629.0))
    assert rules.finish == Place(config["route"]["finish"]["name"], 700.0)
    assert rules.drive_from.isoformat() == "08:00:00"


# ---------------------------------------------------------------- the forecast


def row(km, valid, issued, ghi=100.0, **kw):
    # A weather_forecasts row as the database gives it (0 = no value for DNI, DHI and the bands)
    return SimpleNamespace(
        km=km, valid_time=valid, issued_at=issued, ghi_w_m2=ghi,
        dni_w_m2=kw.get("dni", 0.0), dhi_w_m2=kw.get("dhi", 0.0),
        wind_speed_ms=kw.get("wind", 4.0), wind_dir_deg=kw.get("wind_from", 90.0),
        temp_c=kw.get("temp", 30.0),
        ghi_p10=kw.get("p10", 0.0), ghi_p50=kw.get("p50", 0.0), ghi_p90=kw.get("p90", 0.0),
        source="open-meteo",
    )  # fmt: skip


def test_stored_rows_become_a_forecast_table_with_the_latest_issue():
    # Two points (km 0 and 50), every 3 hours. A newer issue for km 0 at 03:00 replaces that value
    # only. Without DNI and DHI (0 under a sunny GHI) the energy model splits the GHI itself (Erbs).
    old, new = T0 - timedelta(hours=12), T0 - timedelta(hours=6)
    rows = [row(km, T0 + timedelta(hours=h), old) for km in (0.0, 50.0) for h in (0, 3, 6)]
    rows.append(row(0.0, T0 + timedelta(hours=3), new, ghi=900.0))
    forecast, points = forecast_table(rows)
    table = forecast.merge(points, on="point_id")

    assert points.km.tolist() == [0.0, 50.0]
    assert len(table) == 6 and set(table.step_minutes) == {180}
    newer = (table.km == 0.0) & (table.time_utc == T0 + timedelta(hours=3))
    assert table.shortwave_radiation[newer].tolist() == [900.0]
    assert set(table.shortwave_radiation[~newer]) == {100.0}
    assert set(table.wind_speed_10m) == {4.0} and set(table.wind_direction_10m) == {90.0}
    assert set(table.temperature_2m) == {30.0}
    assert "direct_normal_irradiance" not in table.columns and "diffuse_radiation" not in table.columns


def test_dni_and_dhi_are_kept_when_every_sunny_row_has_them_and_a_missing_band_is_nan():
    # Night rows have 0 for everything, which is a value. A band of zeros is "no band" (NaN); a band
    # with values keeps them. The headwind quantiles are not stored: NaN.
    rows = [
        row(0.0, T0, T0, ghi=600.0, dni=500.0, dhi=200.0, p10=300.0, p50=600.0, p90=800.0),
        row(0.0, T0 + timedelta(hours=1), T0, ghi=0.0),
    ]
    forecast, _ = forecast_table(rows)

    assert forecast.direct_normal_irradiance.tolist() == [500.0, 0.0]
    assert forecast.diffuse_radiation.tolist() == [200.0, 0.0]
    assert forecast.ghi_p10.iloc[0] == 300.0 and np.isnan(forecast.ghi_p10.iloc[1])
    assert forecast.ghi_p90.iloc[0] == 800.0 and np.isnan(forecast.ghi_p90.iloc[1])
    assert forecast.headwind_p10.isna().all() and forecast.headwind_p90.isna().all()
    assert set(forecast.step_minutes) == {60}


def test_the_p10_and_p90_days_come_from_the_ensemble():
    # With an ensemble: the risk check's quantile forecast (P10 300 below the forecast's 600; P90 800).
    rows = [row(0.0, T0, T0, ghi=600.0, dni=500.0, dhi=200.0, p10=300.0, p50=600.0, p90=800.0)]
    forecast, points = forecast_table(rows)
    days, assumed = band_forecasts(forecast, dict.fromkeys(points.point_id, 180.0))

    assert not assumed
    assert days["p50"].shortwave_radiation.tolist() == [600.0]
    assert days["p10"].shortwave_radiation.tolist() == [300.0]
    assert days["p10"].direct_normal_irradiance.tolist() == [250.0]
    assert days["p90"].shortwave_radiation.tolist() == [800.0]


def test_without_an_ensemble_the_band_is_assumed_and_said_so():
    # No band anywhere: P10 = 80 % and P90 = 110 % of the forecast (DNI and DHI with it), as the backend
    # assumed before; `assumed` lets the plan say so.
    rows = [row(0.0, T0, T0, ghi=500.0, dni=400.0, dhi=100.0)]
    forecast, points = forecast_table(rows)
    days, assumed = band_forecasts(forecast, dict.fromkeys(points.point_id, 180.0))

    assert assumed
    assert days["p10"].shortwave_radiation.tolist() == [400.0]
    assert days["p10"].direct_normal_irradiance.tolist() == [320.0]
    assert days["p90"].shortwave_radiation.tolist() == pytest.approx([550.0])
    assert days["p90"].diffuse_radiation.tolist() == pytest.approx([110.0])
    assert days["p10"].wind_speed_10m.tolist() == [4.0]


# ---------------------------------------------------------------- the weather the optimiser reads


SEGMENTS = pd.DataFrame({"segment_id": [0, 1, 2, 3], "lat": [-15.0] * 4, "lon": [133.0] * 4})


def flat_clear_sky(lat, lon, times):
    return np.full(len(times), 1000.0)


def hourly_clear_sky(lat, lon, times):
    return 100.0 * pd.DatetimeIndex(times).hour.to_numpy(dtype=float)  # 300 W/m^2 at 03:00 UTC


class Fixed:
    # Answers with set columns, and remembers the times it was asked for
    def __init__(self, **columns):
        self.columns, self.asked = columns, None

    def interpolate(self, segment_ids, arrival_times):
        self.asked = pd.DatetimeIndex(arrival_times)
        n = len(segment_ids)
        columns = {k: np.asarray(v)[:n] for k, v in self.columns.items()}
        return pd.DataFrame({"segment_id": np.asarray(segment_ids), "time_utc": self.asked, **columns})


def test_clear_sky_where_there_is_no_forecast():
    # P50 of a clear sky: 95 % of it (the backend's band for a clear sky), calm, 25 °C
    rows = ClearSky(SEGMENTS, 0.95, flat_clear_sky).interpolate([0, 1], [T0, T0])

    assert rows.shortwave_radiation.tolist() == [950.0, 950.0]
    assert rows.wind_speed_10m.tolist() == [0.0, 0.0] and rows.temperature_2m.tolist() == [25.0, 25.0]
    assert rows.extrapolated.all()


def test_clear_sky_fills_the_times_the_forecast_does_not_reach():
    # Row 1 is past the forecast's last hour (`interpolate` marks it extrapolated): 80 % of the clear sky
    # (the P10 band), calm, 25 °C, and no DNI / DHI (the energy model splits the GHI). Row 0 is kept.
    base = Fixed(
        shortwave_radiation=[600.0, 600.0], direct_normal_irradiance=[500.0, 500.0],
        diffuse_radiation=[200.0, 200.0], temperature_2m=[30.0, 30.0], wind_speed_10m=[4.0, 4.0],
        wind_direction_10m=[90.0, 90.0], extrapolated=[False, True],
    )  # fmt: skip
    rows = FillWithClearSky(base, SEGMENTS, 0.8, flat_clear_sky).interpolate([0, 1], [T0, T0])

    assert rows.shortwave_radiation.tolist() == [600.0, 800.0]
    assert rows.temperature_2m.tolist() == [30.0, 25.0] and rows.wind_speed_10m.tolist() == [4.0, 0.0]
    assert rows.direct_normal_irradiance.iloc[0] == 500.0 and np.isnan(rows.direct_normal_irradiance.iloc[1])
    assert rows.extrapolated.tolist() == [False, True]


def test_clouds_an_hour_later_keep_their_share_of_the_clear_sky():
    # weather_shift_h = +1: at 04:00 the car meets the clouds forecast for 03:00. The sun is the
    # 04:00 sun (clear sky 400), dimmed as much as the 03:00 forecast dimmed its clear sky (300):
    #   150 of 300 -> 0.5 -> 200;  300 of 300 -> 400;  600 of 300 -> 2, capped at 1.2 -> 480.
    # At 01:00 the 00:00 clear sky is dark (<= 50): no share to carry, the clear sky itself (100).
    # DNI and DHI scale with the GHI; a GHI that was 0 would give all-diffuse light.
    base = Fixed(
        shortwave_radiation=[150.0, 300.0, 600.0, 30.0], direct_normal_irradiance=[100.0, 200.0, 300.0, 0.0],
        diffuse_radiation=[50.0, 100.0, 300.0, 30.0], temperature_2m=[30.0] * 4, wind_speed_10m=[4.0] * 4,
        wind_direction_10m=[90.0] * 4, extrapolated=[False] * 4,
    )  # fmt: skip
    times = [T0 + timedelta(hours=h) for h in (4, 4, 4, 1)]
    rows = ShiftedClouds(base, SEGMENTS, 1.0, hourly_clear_sky).interpolate([0, 1, 2, 3], times)

    assert base.asked.tolist() == [t - timedelta(hours=1) for t in times]
    assert rows.time_utc.tolist() == times
    assert rows.shortwave_radiation.tolist() == pytest.approx([200.0, 400.0, 480.0, 100.0])
    assert rows.direct_normal_irradiance.tolist() == pytest.approx([400 / 3, 800 / 3, 240.0, 0.0])
    assert rows.diffuse_radiation.tolist() == pytest.approx([200 / 3, 400 / 3, 240.0, 100.0])


def test_the_clear_sky_is_the_backends_curve():
    # The same curve as before (and as the web app's sample data), for many times at once
    times = pd.DatetimeIndex([T0, T0 + timedelta(hours=3), T0 + timedelta(hours=10)])
    lat, lon = np.array([-12.5, -20.0, -30.0]), np.array([130.8, 134.0, 136.0])
    expected = [clear_sky_ghi(a, o, t.timestamp()) for a, o, t in zip(lat, lon, times, strict=True)]

    assert clear_sky_w_m2(lat, lon, times) == pytest.approx(expected)


# ---------------------------------------------------------------- the plan, as the API answers


def tiny_plan(night_km: float, kind: str = "night") -> Plan:
    # 1 km at 60, 1 km at 60, 0.5 km at 30 km/h from 16:58 in Darwin; the window closes at 17:00, so
    # the car spends the night at night_km and drives the last 0.5 km at 08:00 next morning (1 min).
    start = datetime(2025, 8, 24, 7, 28, tzinfo=UTC)
    morning = datetime(2025, 8, 24, 22, 30, tzinfo=UTC)
    arrival = [start + timedelta(minutes=1), start + timedelta(minutes=2), morning + timedelta(minutes=1)]
    segments = pd.DataFrame(
        {
            "segment_id": [0, 1, 2],
            "km_start": [0.0, 1.0, 2.0],
            "km_end": [1.0, 2.0, 2.5],
            "speed_kmh": [60.0, 60.0, 30.0],
            "arrival_utc": pd.DatetimeIndex(arrival),
            "soc": [0.9, 0.8, 0.85],
        }
    )
    night = (kind, night_km, start + timedelta(minutes=2), morning, 0.8, 0.85)
    stops = pd.DataFrame([night], columns=STOP_COLUMNS)
    return Plan(segments, stops, start, arrival[-1], final_soc=0.85, min_soc=0.8)


def test_the_series_start_at_the_car_and_give_each_point_what_follows_it():
    # Point 0 is where and when the car starts, with its SoC; point i is the end of segment i - 1,
    # with the SoC there. Speed and power are those of the segment that starts at the point (the
    # finish keeps the last speed, with no power).
    plan = tiny_plan(night_km=2.0)
    socs = {"p10": np.array([0.8, 0.6, 0.65]), "p50": np.array([0.9, 0.8, 0.85]), "p90": np.ones(3)}
    series = plan_series(plan, plan.start_utc, 1.0, socs, np.array([100.0, 200.0, 300.0]),
                         np.array([1000.0, 1000.0, 500.0]))  # fmt: skip

    assert series["km"] == [0.0, 1.0, 2.0, 2.5]
    assert series["time_utc"] == [plan.start_utc, *plan.segments.arrival_utc]
    assert series["speed_kmh"] == [60.0, 60.0, 30.0, 30.0]
    assert series["soc"]["p10"] == pytest.approx([1.0, 0.8, 0.6, 0.65])
    assert series["soc"]["p50"] == pytest.approx([1.0, 0.9, 0.8, 0.85])
    assert series["solar_power_w"] == [100.0, 200.0, 300.0, 0.0]
    assert series["motor_power_w"] == [1000.0, 1000.0, 500.0, 0.0]


def test_race_days_end_at_each_night_on_the_way():
    # The night at km 2 ends day 1 (24 Aug); day 2 is the next local date. A night where the car
    # starts (before the window opens) is before it moves: one day.
    assert race_days(tiny_plan(night_km=2.0), 0.0) == [
        {"day": 1, "start_km": 0.0, "end_km": 2.0},
        {"day": 2, "start_km": 2.0, "end_km": 2.5},
    ]
    assert race_days(tiny_plan(night_km=0.0), 0.0) == [{"day": 1, "start_km": 0.0, "end_km": 2.5}]


def test_a_control_stop_the_window_closes_during_ends_the_day_too():
    # The optimiser keeps a control stop reached just before 17:00 as one stop until the morning
    # (kind control_stop): it ends day 1 like a night.
    assert race_days(tiny_plan(night_km=2.0, kind="control_stop"), 0.0) == [
        {"day": 1, "start_km": 0.0, "end_km": 2.0},
        {"day": 2, "start_km": 2.0, "end_km": 2.5},
    ]


def test_a_replan_numbers_its_days_from_the_race_start():
    # Re-planned from the road two days after the race set off: its first day is race day 3, not 1
    plan = tiny_plan(night_km=2.0)
    race_start = plan.start_utc - timedelta(days=2)
    assert race_days(plan, 0.0, race_start=race_start) == [
        {"day": 3, "start_km": 0.0, "end_km": 2.0},
        {"day": 4, "start_km": 2.0, "end_km": 2.5},
    ]


def test_the_cruise_speed_is_the_average_moving_speed():
    # 2.5 km in 1 + 1 + 1 min of driving: 50 km/h (the night is not moving time)
    assert moving_kmh(tiny_plan(night_km=2.0)) == pytest.approx(50.0)
