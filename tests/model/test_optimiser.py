# Speed optimiser (MOD-06), written before the code.
#
# A car with no losses (drivetrain and battery 100 %, array not slowed by heat) on a flat road with
# no wind, so each expected value can be worked out by hand:
#   force at v m/s:    F = 0.5 * rho * CdA * v^2 + Crr * m * g
#   energy per km:     F * 1000 m / 3600 = Wh/km
#   air at 15 °C:      rho = 101325 / (287.05 * 288.15) = 1.225 kg/m^3
#   90 km/h (25 m/s):  0.5 * 1.225 * 0.1 * 625 + 0.005 * 200 * 9.81 = 48.09 N -> 13.36 Wh/km
# The weather (but for the last test) is the same everywhere at every hour, with DNI 0 and DHI = GHI:
# a flat array then gets exactly the GHI, so the array gives GHI * 4 m^2 * 25 % (500 W/m^2 -> 500 W).

from datetime import UTC, date, datetime, time, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.optimiser import make_stages, optimise, optimiser
from solar_race_planner.model.race_rules import RaceRules

pytest.importorskip("pvlib")  # the energy model takes the sun and cell temperature from pvlib (MOD-02)

RHO = 101_325 / (287.05 * 288.15)
ACST = timezone(timedelta(hours=9, minutes=30))  # the local clock in August
DAY_1 = date(2025, 8, 24)


def at(clock: str, day: int = 1) -> datetime:
    # Local clock time on day `day` (1 = the first), as UTC
    local_day = DAY_1 + timedelta(days=day - 1)
    return datetime.combine(local_day, time.fromisoformat(clock), tzinfo=ACST).astimezone(UTC)


def seconds(span: timedelta) -> float:
    return span.total_seconds()


def wh_per_km(speed_kmh: float) -> float:
    v = speed_kmh / 3.6
    return (0.5 * RHO * 0.1 * v**2 + 0.005 * 200.0 * 9.81) * 1000 / 3600


def make_car(capacity_wh: float = 100_000.0) -> CarConfig:
    return CarConfig.model_validate(
        {
            "name": "test car",
            "mass_kg": 200.0,
            "cda_m2": 0.1,
            "crr": 0.005,
            "drivetrain_eff": 1.0,
            "max_speed_kmh": 110.0,
            "array": {"area_m2": 4.0, "efficiency": 0.25, "temp_coeff_per_c": 0.0},
            "battery": {"capacity_wh": capacity_wh, "min_soc": 0.1, "charge_eff": 1.0, "discharge_eff": 1.0},
        }
    )


def road(to_km: float, from_km: float = 0.0, limits: dict | None = None) -> pd.DataFrame:
    # 100 m segments from from_km to to_km, driving south. limits: {(km_from, km_to): km/h}, 110 elsewhere
    ids = np.arange(round(from_km * 10), round(to_km * 10))
    km_start = ids / 10
    limit = np.full(len(ids), 110.0)
    for (a, b), kmh in (limits or {}).items():
        limit[(km_start > a - 1e-9) & (km_start < b - 1e-9)] = kmh
    return pd.DataFrame(
        {
            "segment_id": ids,
            "km_start": km_start,
            "km_end": (ids + 1) / 10,
            "lat": -15.0,
            "lon": 133.0,
            "heading_deg": 180.0,
            "speed_limit_kmh": limit,
        }
    )


def race_rules(finish_km: float, stops: dict[str, float] | None = None) -> RaceRules:
    # The race rules of configs/race.bwsc.yaml on a short route with one clock
    return RaceRules.from_config(
        {
            "driving_window": ["08:00", "17:00"],
            "end_of_day": {"allowance_minutes": 10, "penalty_within": 1, "penalty_beyond": 2},
            "control_stop_minutes": 30,
            "static_charging_windows": [["06:15", "08:00"], ["17:00", "19:15"]],
            "clock": [{"region": "North", "timezone": "Australia/Darwin"}],
            "control_stops": [{"name": name, "km": km} for name, km in (stops or {}).items()],
            "route": {"start": {"name": "Start", "km": 0}, "finish": {"name": "Finish", "km": finish_km}},
        }
    )


class SameWeather:
    # The same weather on every segment at every time, in SegmentWeather's columns (WX-06)
    def __init__(self, ghi_w_m2: float = 0.0, temp_c: float = 15.0):
        self.ghi_w_m2 = ghi_w_m2
        self.temp_c = temp_c

    def interpolate(self, segment_ids, arrival_times) -> pd.DataFrame:
        n = len(segment_ids)
        return pd.DataFrame(
            {
                "segment_id": np.asarray(segment_ids),
                "shortwave_radiation": np.full(n, self.ghi_w_m2),
                "direct_normal_irradiance": np.zeros(n),
                "diffuse_radiation": np.full(n, self.ghi_w_m2),
                "temperature_2m": np.full(n, self.temp_c),
                "wind_speed_10m": np.zeros(n),
                "wind_direction_10m": np.zeros(n),
            }
        )


class RisingSun(SameWeather):
    # GHI from 0 at 06:30 local time up to 1000 W/m^2 at 12:15 and back to 0 at 18:00
    def interpolate(self, segment_ids, arrival_times) -> pd.DataFrame:
        times = pd.DatetimeIndex(arrival_times).tz_convert(ACST)
        hour = times.hour + times.minute / 60 + times.second / 3600
        ghi = np.clip(1000 * np.sin(np.pi * (hour - 6.5) / 11.5), 0, None)
        rows = super().interpolate(segment_ids, arrival_times)
        return rows.assign(shortwave_radiation=ghi, diffuse_radiation=ghi)


def test_stages_are_cut_at_control_stops_and_split_evenly():
    # 10 km with a control stop at km 4, stages of at most 3 km:
    # 0-4 km needs 2 stages (2 km each), 4-10 km needs 2 (3 km each). Positions: 10 per km.
    stages = make_stages(road(10.0), race_rules(10.0, {"Stop": 4.0}), stage_km=3.0)
    assert stages.tolist() == [0, 20, 40, 70, 100]


def test_with_a_big_battery_and_no_sun_it_drives_at_top_speed():
    # 20 km at 110 km/h = 654.5 s, using 20 x 18.61 Wh of 100 kWh.
    plan = optimise(make_car(), road(20.0), SameWeather(), race_rules(20.0), at("08:00"))
    assert (plan.segments.speed_kmh == 110).all()
    assert seconds(plan.finish_utc - at("08:00")) == pytest.approx(20 / 110 * 3600, abs=0.01)
    assert plan.final_soc == pytest.approx(1 - 20 * wh_per_km(110) / 100_000)


def test_the_speed_limit_caps_the_speed():
    # 60 km/h from km 5 to 10, 110 elsewhere: 15 km / 110 + 5 km / 60.
    segments = road(20.0, limits={(5, 10): 60})
    plan = optimise(make_car(), segments, SameWeather(), race_rules(20.0), at("08:00"))
    in_town = (plan.segments.km_start > 5 - 1e-9) & (plan.segments.km_start < 10 - 1e-9)
    assert (plan.segments.speed_kmh[in_town] == 60).all()
    assert (plan.segments.speed_kmh[~in_town] == 110).all()
    assert seconds(plan.finish_utc - at("08:00")) == pytest.approx((15 / 110 + 5 / 60) * 3600, abs=0.01)


def test_a_tight_battery_sets_the_speed_and_the_soc_never_goes_below_the_floor():
    # Two 10 km stages. 90 km/h all the way needs 20 x 13.36 = 267.2 Wh; the battery has 1 Wh more
    # than that above the floor. 95 on one stage costs 10 x (14.57 - 13.36) = 12 Wh more: too much.
    # 85 + 95 (10 x (12.21 + 14.57) = 267.8 Wh) fits, but is slower than 90 + 90 (drag grows with v^2).
    # So 90 everywhere: 20 km in 800 s, ending 1 Wh above the floor.
    car = make_car(capacity_wh=(20 * wh_per_km(90) + 1.0) / 0.9)
    plan = optimise(car, road(20.0), SameWeather(), race_rules(20.0), at("08:00"))
    assert (plan.segments.speed_kmh == 90).all()
    assert seconds(plan.finish_utc - at("08:00")) == pytest.approx(800.0, abs=0.01)
    assert plan.segments.soc.min() >= 0.1
    assert plan.min_soc >= 0.1
    assert plan.final_soc == pytest.approx(0.1 + 1.0 / car.battery.capacity_wh)


def test_the_route_laid_out_once_plans_for_any_floor():
    # The battery of the test above. At its own floor (10 %) the plan is 90 everywhere; at a floor of
    # 0 the same layout gives what optimise() gives a car whose floor is 0 (10 % more to spend: faster).
    # A floor above the start SoC is refused, as optimise() refuses it.
    car = make_car(capacity_wh=(20 * wh_per_km(90) + 1.0) / 0.9)
    plan_above = optimiser(car, road(20.0), SameWeather(), race_rules(20.0), at("08:00"))
    assert (plan_above(0.1).segments.speed_kmh == 90).all()
    no_floor = car.model_copy(update={"battery": car.battery.model_copy(update={"min_soc": 0.0})})
    expected = optimise(no_floor, road(20.0), SameWeather(), race_rules(20.0), at("08:00"))
    assert plan_above(0.0).finish_utc == expected.finish_utc
    assert plan_above(0.0).segments.speed_kmh.tolist() == expected.segments.speed_kmh.tolist()
    assert plan_above(0.0).finish_utc < plan_above(0.1).finish_utc
    with pytest.raises(ValueError, match="outside"):
        plan_above(1.01)


def test_a_control_stop_adds_thirty_minutes_while_the_array_charges():
    # The array gives 500 W all the time. 2 x 10 km at 110 km/h (654.5 s) draw 20 x 18.61 Wh and get
    # 500 W x 654.5 s back; the 30-minute stop at km 10 gives 500 W x 0.5 h = 250 Wh.
    car = make_car(capacity_wh=10_000.0)
    rules = race_rules(20.0, {"Stop": 10.0})
    plan = optimise(car, road(20.0), SameWeather(ghi_w_m2=500), rules, at("08:00"), start_soc=0.5)
    assert seconds(plan.finish_utc - at("08:00")) == pytest.approx(20 / 110 * 3600 + 1800, abs=0.01)
    assert len(plan.stops) == 1
    stop = plan.stops.iloc[0]
    assert (stop.kind, stop.km) == ("control_stop", 10.0)
    assert stop.end_utc - stop.start_utc == timedelta(minutes=30)
    assert stop.soc_end - stop.soc_start == pytest.approx(250 / 10_000)
    drive_wh = 20 * wh_per_km(110) - 500 * (20 / 110)
    assert plan.final_soc == pytest.approx(0.5 + (250 - drive_wh) / 10_000)


def test_at_five_pm_the_car_stops_where_it_is_and_drives_on_the_next_morning():
    # From 16:50 at 110 km/h, 17:00 comes at km 18.33, inside the segment 18.3-18.4 km. The car
    # finishes it: km 18.4 at 17:00:02.18, and those 2.18 s past the window cost 2.18 s next morning.
    # The last 1.6 km take 52.36 s from 08:00:02.18.
    plan = optimise(make_car(), road(20.0), SameWeather(), race_rules(20.0), at("16:50"))
    over = 18.4 / 110 * 3600 - 600
    assert (plan.segments.speed_kmh == 110).all()
    night = plan.stops.iloc[0]
    assert (night.kind, night.km) == ("night", 18.4)
    assert seconds(night.start_utc - at("17:00")) == pytest.approx(over, abs=0.01)
    assert seconds(night.end_utc - at("08:00", day=2)) == pytest.approx(over, abs=0.01)
    expected = over + 1.6 / 110 * 3600
    assert seconds(plan.finish_utc - at("08:00", day=2)) == pytest.approx(expected, abs=0.01)


def test_overnight_the_array_charges_only_while_the_pack_is_unsealed():
    # The same run with 500 W from the array day and night: the night stop charges only from
    # 17:00:02 to 19:15 and from 06:15 to 08:00:02, exactly 4 h -> 2000 Wh.
    car = make_car(capacity_wh=10_000.0)
    plan = optimise(car, road(20.0), SameWeather(ghi_w_m2=500), race_rules(20.0), at("16:50"), start_soc=0.5)
    night = plan.stops.iloc[0]
    assert night.kind == "night"
    assert night.soc_end - night.soc_start == pytest.approx(2000 / 10_000)


def test_a_full_battery_takes_no_more_charge():
    # The same night from a full battery: 10 min of driving take 2.6 % (2047 W - 500 W), the night's
    # 2000 Wh (20 %) fill it to exactly 100 %, and the last 1.6 km drain it from there.
    car = make_car(capacity_wh=10_000.0)
    plan = optimise(car, road(20.0), SameWeather(ghi_w_m2=500), race_rules(20.0), at("16:50"))
    assert plan.stops.iloc[0].soc_end == 1.0
    assert plan.segments.soc.max() <= 1.0
    last_wh = 1.6 * wh_per_km(110) - 500 * (1.6 / 110)
    assert plan.final_soc == pytest.approx(1 - last_wh / 10_000)


def test_replans_the_rest_of_the_route_from_where_the_car_is():
    # At km 10 at 09:00 with 60 %: only the last 10 km, 327.3 s at 110 km/h.
    rest = road(20.0, from_km=10.0)
    plan = optimise(make_car(), rest, SameWeather(), race_rules(20.0), at("09:00"), start_soc=0.6)
    assert plan.segments.km_start.iloc[0] == 10.0
    assert seconds(plan.finish_utc - at("09:00")) == pytest.approx(10 / 110 * 3600, abs=0.01)
    assert plan.final_soc == pytest.approx(0.6 - 10 * wh_per_km(110) / 100_000)


def test_refuses_when_no_speed_keeps_the_soc_above_the_floor():
    # Even 50 km/h needs 20 x 6.0 = 120 Wh; the battery has 90 Wh above the floor and there is no sun.
    with pytest.raises(ValueError, match="floor"):
        optimise(make_car(capacity_wh=100.0), road(20.0), SameWeather(), race_rules(20.0), at("08:00"))


def test_a_finer_soc_grid_gives_almost_the_same_time():
    # The ticket's watch-out: keeping only the earliest arrival per SoC bin is an approximation, since
    # arriving later in more sun can be better. On 100 km in a rising sun with a battery too small
    # for top speed, 0.25 % bins must give a time within 0.5 % of 0.5 % bins.
    car = make_car(capacity_wh=800.0)
    args = (car, road(100.0, limits={(20, 25): 60}), RisingSun(), race_rules(100.0), at("08:00"))
    coarse = optimise(*args, soc_step=0.005)
    fine = optimise(*args, soc_step=0.0025)
    assert (coarse.segments.speed_kmh < 110).any()  # the battery sets the speed somewhere
    assert fine.min_soc >= 0.1
    assert seconds(fine.total_time) == pytest.approx(seconds(coarse.total_time), rel=0.005)
