"""The race planner on the race config's corridor and on stored-like route and forecast rows (no DB)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.planner import (
    PLAN_OPTIONS,
    TIMEZONE,
    PlanInputs,
    PlannerInputError,
    PlanningData,
    RaceRules,
    Weather,
    nominal_route,
    plan_race,
    route_from_segments,
)

ROOT = Path(__file__).parents[2]
START = datetime(2025, 8, 23, 22, 30, tzinfo=UTC)  # 08:00 race time, 24 Aug


@pytest.fixture(scope="module")
def car() -> CarConfig:
    return CarConfig.from_yaml(ROOT / "configs" / "car.reference.yaml")


@pytest.fixture(scope="module")
def rules() -> RaceRules:
    return RaceRules.from_yaml(ROOT / "configs" / "race.bwsc.yaml")


@pytest.fixture(scope="module")
def data(rules) -> PlanningData:
    return PlanningData(nominal_route(rules), Weather(), rules)


def plan(data, car, **overrides):
    inputs = {"start_km": 0.0, "start_time": START, "start_soc": 1.0, "car": car, **overrides}
    return plan_race(data, PlanInputs(**inputs))


def test_full_plan_reaches_finish_within_battery_and_rules(data, car, rules):
    result = plan(data, car)
    response = result.to_response()

    assert result.feasible
    assert response["km"][0] == 0.0
    assert response["km"][-1] == pytest.approx(rules.finish_km)
    n = len(response["km"])
    assert all(len(response[k]) == n for k in ("time_utc", "speed_kmh", "soc", "soc_p10", "soc_p90"))
    assert min(response["soc"]) >= car.battery.min_soc
    assert response["stops"][0] == {"kind": "start", "name": rules.start_name, "km": 0.0}
    assert response["stops"][-1]["kind"] == "finish"
    assert [s["name"] for s in response["stops"][1:-1]] == [s[0] for s in rules.control_stops]
    assert response["days"][0]["start_km"] == 0.0 and response["days"][-1]["end_km"] == response["km"][-1]
    assert max(response["speed_kmh"]) <= car.max_speed_kmh

    # Moving only in the driving window (a step may end a few minutes past 17:00).
    zone = ZoneInfo(TIMEZONE)
    for t in result.time_utc[:-1]:
        local = t.astimezone(zone)
        assert rules.drive_from_h <= local.hour + local.minute / 60 <= rules.drive_until_h + 0.25


def test_bands_order_soc_and_safety(data, car):
    on_p50 = plan(data, car, weather="p50")
    on_p10 = plan(data, car, weather="p10")

    assert all(
        lo <= mid <= hi for lo, mid, hi in zip(*(on_p50.soc[b] for b in ("p10", "p50", "p90")), strict=True)
    )
    assert on_p10.safe_under_p10
    assert on_p10.total_time_hours > on_p50.total_time_hours  # planning for clouds costs time


@pytest.mark.parametrize(
    "change",
    [{"start_soc": 0.6}, {"cda_factor": 1.1}, {"weather": "p10"}],
)
def test_worse_conditions_never_plan_faster(data, car, change):
    assert plan(data, car, **change).total_time_hours > plan(data, car).total_time_hours


def test_replan_starts_at_live_state(data, car):
    now = datetime(2025, 8, 26, 1, 15, tzinfo=UTC)
    result = plan(data, car, start_km=1500.0, start_time=now, start_soc=0.65)
    response = result.to_response()

    assert response["km"][0] == 1500.0
    assert result.time_utc[0] == now
    assert response["soc"][0] == pytest.approx(0.65)
    assert response["stops"][0] == {"kind": "start", "name": "Re-plan point", "km": 1500.0}
    assert all(s["km"] > 1500.0 for s in response["stops"][1:])


def test_constant_strategy_holds_one_speed(data, car):
    result = plan(data, car, strategy="constant")
    assert len({round(v, 6) for v in result.speed_kmh}) == 1


# ---------------------------------------------------------------- the MOD optimiser behind it (MOD-10)


def test_the_plan_comes_from_the_dp_optimiser_and_its_forecast_loop(data, car):
    response = plan(data, car).to_response()
    assert response["provenance"]["model_name"] == "dp_forecast_loop_v1"


def test_the_band_marks_where_the_pessimistic_day_breaks_the_floor(data, car):
    # Planned on P50 the battery ends near its floor, so the P10 day (less sun on the same speeds,
    # MOD-08) goes below it: first_unsafe_km is the first km point where soc_p10 is under min_soc.
    # Planned on P10 itself, it never does.
    on_p50 = plan(data, car).to_response()
    floor = car.battery.min_soc
    below = [km for km, s in zip(on_p50["km"], on_p50["soc_p10"], strict=True) if s < floor - 1e-9]

    assert not on_p50["safe_under_p10"]
    assert on_p50["first_unsafe_km"] == pytest.approx(below[0])
    on_p10 = plan(data, car, weather="p10").to_response()
    assert on_p10["safe_under_p10"] and on_p10["first_unsafe_km"] is None


def test_when_no_speed_keeps_the_floor_it_shows_the_slowest_and_says_so(data, car):
    # A car with almost no array cannot cross the continent on one battery: not feasible, the slowest
    # speed the optimiser has (the SoC clipped at 0 where the energy runs out), and a note.
    dim = car.model_copy(update={"array": car.array.model_copy(update={"area_m2": 0.01})})
    result = plan(data, dim)

    assert not result.feasible
    assert set(result.speed_kmh) == {float(PLAN_OPTIONS["speeds_kmh"][0])}
    assert min(result.soc["p50"]) == 0.0
    assert "slowest" in result.provenance["notes"]


def test_the_roads_roughness_comes_from_the_stored_segments(rules):
    # z0 is averaged as a logarithm over the km (DAT-05): 0.01 m and 0.1 m give 0.0316 m
    segments = [_segment(i / 10, roughness_z0=0.01 if i < 5 else 0.1) for i in range(20)]
    route = route_from_segments(segments, rules)
    assert route.points[0].z0_m == pytest.approx(10**-1.5)


def test_bad_inputs_are_rejected(data, car):
    with pytest.raises(PlannerInputError):
        plan(data, car, start_km=5000.0)
    with pytest.raises(PlannerInputError):
        plan(data, car, start_time=START.replace(tzinfo=None))
    with pytest.raises(PlannerInputError):
        plan(data, car.model_copy(update={"drivetrain_eff": 0.0}))


def _segment(km, **kw):
    return SimpleNamespace(
        km=km,
        latitude=-12.5,
        longitude=130.9,
        slope_pct=kw.get("slope_pct", 0.0),
        heading_deg=180.0,  # due south
        speed_limit_kmh=kw.get("speed_limit_kmh", 110.0),
        is_control_stop=kw.get("stop", False),
        control_stop_name="Halfway" if kw.get("stop") else None,
        roughness_z0=kw.get("roughness_z0", 0.03),
    )


def _forecasts(ghi, wind_from_deg=180.0, wind_ms=0.0):
    """Hourly rows at km 0 and 50 for four days, `ghi` in daylight hours (race clock 07:00-18:00)."""
    rows = []
    for hour in range(96):
        t = START - timedelta(hours=1) + timedelta(hours=hour)
        local = t.astimezone(ZoneInfo(TIMEZONE)).hour
        g = ghi if 7 <= local < 18 else 0.0
        for km in (0.0, 50.0):
            rows.append(
                SimpleNamespace(
                    km=km,
                    issued_at=START - timedelta(hours=6),
                    valid_time=t,
                    ghi_w_m2=g,
                    ghi_p10=0.0,
                    ghi_p50=0.0,
                    ghi_p90=0.0,
                    wind_speed_ms=wind_ms,
                    wind_dir_deg=wind_from_deg,
                    temp_c=30.0,
                )
            )
    return rows


def test_stored_route_and_forecast_drive_the_plan(rules, car):
    segments = [_segment(i / 10, stop=(i == 500)) for i in range(1000)]  # 100 km, a stop at km 50
    route = route_from_segments(segments, rules)
    assert route.end_km == pytest.approx(100.0)

    sunny = PlanningData(route, Weather(_forecasts(900.0)), rules)
    calm = plan(sunny, car, start_soc=0.3)
    response = calm.to_response()
    assert response["provenance"]["weather_source"] == "database weather_forecasts"
    assert [s["name"] for s in response["stops"]] == [rules.start_name, "Halfway", rules.finish_name]

    # Wind from the south into a southbound car is a headwind: it costs time.
    windy = PlanningData(route, Weather(_forecasts(900.0, wind_from_deg=180.0, wind_ms=8.0)), rules)
    assert plan(windy, car, start_soc=0.3).total_time_hours > calm.total_time_hours

    # Cloud: same route, a dim forecast makes the speed plan slower.
    dim = PlanningData(route, Weather(_forecasts(250.0)), rules)
    assert plan(dim, car, start_soc=0.3).cruise_kmh < calm.cruise_kmh
