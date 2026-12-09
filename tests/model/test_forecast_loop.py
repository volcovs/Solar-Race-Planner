# Arrival-time <-> forecast loop (MOD-07), written before the code.
#
# The car, road, rules and weather of test_optimiser.py (no losses, flat, no wind), so each expected
# value can be worked out by hand:
#   90 km/h: 13.36 Wh/km, 100 m in 4 s;   60 km/h: 7.45 Wh/km, 100 m in 6 s
#   with DNI 0 and DHI = GHI a flat array gets the GHI, and gives GHI * 4 m^2 * 25 % (1000 -> 1000 W)
#
# MiddleSun puts 1000 W/m^2 on segment 100 only (km 10.0-10.1). On a 20 km road planned as one stage,
# that is the segment the optimiser reads the weather at, so the plan believes the sun shines on all
# 20 km; the check reads every segment and finds it on 100 m.

import math
from datetime import timedelta

import numpy as np
import pandas as pd
import pytest
from test_optimiser import SameWeather, at, make_car, race_rules, road, wh_per_km  # same test car

from solar_race_planner.model.forecast_loop import check_plan, eta_change_min, plan_until_consistent
from solar_race_planner.model.optimiser import STOP_COLUMNS, Plan, optimise
from solar_race_planner.model.wind import DEFAULT_Z0_M

pytest.importorskip("pvlib")


class MiddleSun(SameWeather):
    # 1000 W/m^2 on segment 100 (km 10.0-10.1), none anywhere else
    def interpolate(self, segment_ids, arrival_times):
        rows = super().interpolate(segment_ids, arrival_times)
        ghi = np.where(np.asarray(segment_ids) == 100, 1000.0, 0.0)
        return rows.assign(shortwave_radiation=ghi, diffuse_radiation=ghi)


class SideWind(SameWeather):
    # 500 W/m^2 and 5 m/s at 10 m from the east: all crosswind for a car driving south
    def interpolate(self, segment_ids, arrival_times):
        rows = super().interpolate(segment_ids, arrival_times)
        return rows.assign(wind_speed_10m=5.0, wind_direction_10m=90.0)


ONE_STAGE = {"stage_km": 20.0}  # 20 km as one stage: the optimiser reads the weather at segment 100


# ---------------------------------------------------------------- the check


def test_the_check_gives_the_plans_soc_when_the_weather_is_the_same_everywhere():
    # As in test_optimiser: 500 W from the array all the time, 2 x 10 km at 110 km/h and a 30-minute
    # control stop at km 10 that charges 250 Wh. Same weather everywhere, so reading it per segment
    # changes nothing: the check's SoC is the plan's.
    car, weather, rules = (
        make_car(capacity_wh=10_000.0),
        SameWeather(ghi_w_m2=500),
        race_rules(20.0, {"Stop": 10.0}),
    )
    plan = optimise(car, road(20.0), weather, rules, at("08:00"), start_soc=0.5)
    check = check_plan(car, road(20.0), weather, rules, plan, start_soc=0.5)

    assert check.segment_id.tolist() == plan.segments.segment_id.tolist()
    assert (check.arrival_utc == plan.segments.arrival_utc).all()
    assert (check.ghi_w_m2 == 500).all()
    assert check.soc.to_numpy() == pytest.approx(plan.segments.soc.to_numpy(), abs=1e-9)
    drive_wh = 20 * wh_per_km(110) - 500 * (20 / 110)
    assert check.soc.iloc[-1] == pytest.approx(0.5 + (250 - drive_wh) / 10_000)


def test_the_check_gives_the_array_and_drivetrain_power_on_each_segment():
    # For the plan's power curves (GET /plan, MOD-10). 500 W/m^2 on 4 m^2 at 25 %: 500 W from the
    # array. At 110 km/h the drivetrain takes 18.61 Wh/km x 110 km/h = 2047 W (no losses).
    car, weather, rules = make_car(capacity_wh=10_000.0), SameWeather(ghi_w_m2=500), race_rules(20.0)
    plan = optimise(car, road(20.0), weather, rules, at("08:00"), start_soc=0.5)
    check = check_plan(car, road(20.0), weather, rules, plan, start_soc=0.5)

    assert check.array_w.to_numpy() == pytest.approx(np.full(200, 500.0))
    assert check.motor_w.to_numpy() == pytest.approx(np.full(200, wh_per_km(110) * 110))


def test_the_check_charges_overnight_only_while_the_pack_is_unsealed():
    # From 16:50 at 110 km/h: the night at km 18.4 charges 500 W for exactly 4 h (17:00:02-19:15 and
    # 06:15-08:00:02) = 2000 Wh, and the 20 km take 20 x 18.61 Wh - 500 W x 654.5 s.
    car, weather, rules = make_car(capacity_wh=10_000.0), SameWeather(ghi_w_m2=500), race_rules(20.0)
    plan = optimise(car, road(20.0), weather, rules, at("16:50"), start_soc=0.5)
    check = check_plan(car, road(20.0), weather, rules, plan, start_soc=0.5)

    drive_wh = 20 * wh_per_km(110) - 500 * (20 / 110)
    assert check.soc.iloc[-1] == pytest.approx(0.5 + (2000 - drive_wh) / 10_000)
    assert check.soc.to_numpy() == pytest.approx(plan.segments.soc.to_numpy(), abs=1e-9)


def test_the_check_finds_the_sun_where_it_really_is():
    # At 90 km/h the plan believes in 1000 W for all 800 s (222.2 Wh); the sun is on segment 100 only,
    # for 4 s (1.1 Wh). From a full 1000 Wh battery: 20 x 13.36 Wh - 1.1 Wh.
    car, weather, rules = make_car(capacity_wh=1000.0), MiddleSun(), race_rules(20.0)
    plan = optimise(car, road(20.0), weather, rules, at("08:00"), speeds_kmh=[90], **ONE_STAGE)
    check = check_plan(car, road(20.0), weather, rules, plan)

    assert plan.final_soc == pytest.approx(1 - (20 * wh_per_km(90) - 1000 * 800 / 3600) / 1000)
    assert check.soc.iloc[-1] == pytest.approx(1 - (20 * wh_per_km(90) - 1000 * 4 / 3600) / 1000)
    assert check.ghi_w_m2.tolist() == [1000.0 if i == 100 else 0.0 for i in range(200)]


def test_a_parked_car_is_cooled_by_the_whole_wind():
    # Cells that lose 0.4 %/°C, parked 30 min at the control stop in a crosswind. At 1 m the wind is
    # 5 m/s x ln(1/0.03) / ln(10/0.03) = 3.02 m/s, all of it over the array, so the cells are at
    # 15 + 500 / (12.5 + 3.42 x 3.02) = 36.9 °C and give 500 W x (1 - 0.004 x 11.9) = 476 W -> 238 Wh.
    # The check must count the same as the plan, which takes the whole wind (MOD-06).
    hot = make_car().array.model_copy(update={"temp_coeff_per_c": -0.004})
    car = make_car(capacity_wh=10_000.0).model_copy(update={"array": hot})
    weather, rules = SideWind(ghi_w_m2=500), race_rules(20.0, {"Stop": 10.0})
    plan = optimise(car, road(20.0), weather, rules, at("08:00"), start_soc=0.5)
    check = check_plan(car, road(20.0), weather, rules, plan, start_soc=0.5)

    wind = 5.0 * math.log(1 / DEFAULT_Z0_M) / math.log(10 / DEFAULT_Z0_M)
    cell_c = 15 + 500 / (12.5 + 3.42 * wind)
    stop = plan.stops.iloc[0]
    assert (stop.soc_end - stop.soc_start) * 10_000 == pytest.approx(500 * (1 - 0.004 * (cell_c - 25)) * 0.5)
    assert check.soc.to_numpy() == pytest.approx(plan.segments.soc.to_numpy(), abs=1e-9)


# ---------------------------------------------------------------- the loop


def plan_with(arrivals: list[str], night_after: int) -> Plan:
    # Three segments with these local arrival times ("+" = the next day) and a night 17:00-08:00 after
    # segment `night_after`
    when = [at(a.rstrip("+"), day=2 if a.endswith("+") else 1) for a in arrivals]
    segments = pd.DataFrame(
        {
            "segment_id": [0, 1, 2],
            "km_start": [0.0, 0.1, 0.2],
            "km_end": [0.1, 0.2, 0.3],
            "speed_kmh": 60.0,
            "arrival_utc": pd.to_datetime(when, utc=True),
            "soc": 0.5,
        }
    )
    km = segments.km_end.iloc[night_after]
    night = ("night", km, pd.Timestamp(at("17:00")), pd.Timestamp(at("08:00", day=2)), 0.5, 0.5)
    stops = pd.DataFrame([night], columns=STOP_COLUMNS)
    return Plan(segments, stops, at("16:50"), when[-1], final_soc=0.5, min_soc=0.5)


def test_a_night_100_m_earlier_is_not_a_15_hour_eta_change():
    # Plan A stops for the night after segment 1, plan B after segment 0. With the 15 h nights left
    # out the ETAs are 16:58, 17:00, 17:02 and 17:00, 17:01, 17:03: they moved by at most 2 min.
    before = plan_with(["16:58", "17:00", "08:02+"], night_after=1)
    after = plan_with(["17:00", "08:01+", "08:03+"], night_after=0)
    assert eta_change_min(before, after) == pytest.approx(2.0)


def test_when_the_check_holds_the_first_plan_is_kept():
    car, weather, rules = make_car(capacity_wh=10_000.0), SameWeather(ghi_w_m2=500), race_rules(20.0)
    result = plan_until_consistent(car, road(20.0), weather, rules, at("08:00"), start_soc=0.5)

    assert result.settled
    assert len(result.log) == 1
    assert math.isnan(result.log.eta_change_min.iloc[0])  # nothing to compare the first plan with
    assert result.plan.finish_utc == optimise(car, road(20.0), weather, rules, at("08:00"), 0.5).finish_utc


def test_when_the_check_breaks_the_floor_it_replans_with_a_margin():
    # 1000 Wh from 35 %, speeds 60 or 90 km/h:
    # 1. The plan picks 90: it believes it ends at 35 % - (267.2 - 222.2) Wh = 30.5 %. The check
    #    ends at 35 % - (267.2 - 1.1) Wh = 8.4 %: below the 10 % floor. The plan overrated the
    #    battery by 1000 W x (800 - 4) s = 221.1 Wh, so the next plan keeps 10 % + 22.11 %.
    # 2. 90 would end at 30.5 % < 32.1 %, so 60: the check ends at 35 % - (149.0 - 1.7) Wh = 20.3 %.
    #    The ETAs moved by up to 20 km x (1/60 - 1/90) h = 6.67 min (the last segment).
    car, weather, rules = make_car(capacity_wh=1000.0), MiddleSun(), race_rules(20.0)
    result = plan_until_consistent(
        car, road(20.0), weather, rules, at("08:00"), start_soc=0.35, speeds_kmh=[60, 90], **ONE_STAGE
    )

    assert result.settled
    assert (result.plan.segments.speed_kmh == 60).all()
    assert result.check.soc.iloc[-1] == pytest.approx(0.35 - (20 * wh_per_km(60) - 1000 * 6 / 3600) / 1000)
    log = result.log
    assert log.iteration.tolist() == [1, 2]
    assert log.planning_floor.to_numpy() == pytest.approx([0.1, 0.1 + 1000 * 796 / 3600 / 1000])
    assert log.checked_min_soc.iloc[0] == pytest.approx(0.35 - (20 * wh_per_km(90) - 1000 * 4 / 3600) / 1000)
    assert log.eta_change_min.iloc[1] == pytest.approx(20 * (1 / 60 - 1 / 90) * 60)
    assert log.finish_utc.tolist() == [at("08:00") + timedelta(hours=h) for h in (20 / 90, 20 / 60)]


def test_it_stops_after_max_iterations_and_says_so():
    car, weather, rules = make_car(capacity_wh=1000.0), MiddleSun(), race_rules(20.0)
    result = plan_until_consistent(
        car, road(20.0), weather, rules, at("08:00"), 0.35, max_iterations=1, speeds_kmh=[60, 90], **ONE_STAGE
    )

    assert not result.settled
    assert len(result.log) == 1
    assert (result.plan.segments.speed_kmh == 90).all()
    assert result.check.soc.min() < 0.1  # the check that failed comes with it


def test_when_no_margin_fits_it_keeps_the_last_plan_and_says_so():
    # From 20 %: the first plan (90) breaks the floor in the check, and a 32.1 % floor is above the
    # 20 % the car starts with, so no plan can keep it.
    car, weather, rules = make_car(capacity_wh=1000.0), MiddleSun(), race_rules(20.0)
    result = plan_until_consistent(
        car, road(20.0), weather, rules, at("08:00"), 0.2, speeds_kmh=[60, 90], **ONE_STAGE
    )

    assert not result.settled
    assert len(result.log) == 1
    assert (result.plan.segments.speed_kmh == 90).all()


def test_when_even_the_first_plan_is_impossible_it_refuses():
    # As in test_optimiser: even 50 km/h needs 120 Wh, the battery has 90 Wh above the floor.
    with pytest.raises(ValueError, match="floor"):
        plan_until_consistent(
            make_car(capacity_wh=100.0), road(20.0), SameWeather(), race_rules(20.0), at("08:00")
        )
