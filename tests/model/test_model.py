import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.demo_segments import SEGMENTS, equal_time_speed
from solar_race_planner.model.model import (
    ARRAY_U0_W_M2K,
    ARRAY_U1_W_S_M3K,
    MAX_REGEN_W,
    aero_force_n,
    air_density_kg_m3,
    array_power_w,
    battery_power_w,
    cell_temperature_c,
    drivetrain_power_w,
    energy_wh,
    poa_irradiance_w_m2,
    segment_energy_wh,
    solar_energy_wh,
    sun_position,
    wheel_power_w,
)

CAR_FILE = Path(__file__).parents[2] / "configs" / "car.reference.yaml"

# The numbers the hand calculations use, written out so that a change to the reference profile
# doesn't move them.
HAND_CAR = {
    "name": "hand-calculation",
    "mass_kg": 260.0,
    "cda_m2": 0.10,
    "crr": 0.006,
    "drivetrain_eff": 0.95,
    "max_speed_kmh": 110.0,
    "array": {"area_m2": 4.0, "efficiency": 0.24, "temp_coeff_per_c": -0.0029},
    "battery": {"capacity_wh": 3060.0, "min_soc": 0.10, "charge_eff": 0.97, "discharge_eff": 0.97},
}

ALICE_SPRINGS = (-23.70, 133.87)
NOON = pd.Timestamp("2027-08-24 03:07", tz="UTC")  # solar noon at Alice Springs, 12:37 local
RHO_25C = 101_325 / (287.05 * 298.15)  # sea level, 25 °C: 1.18393 kg/m³


@pytest.fixture(scope="module")
def car() -> CarConfig:
    return CarConfig.model_validate(HAND_CAR)


def test_reference_profile_loads():
    reference = CarConfig.from_yaml(CAR_FILE)
    assert reference.mass_kg > 0
    assert reference.array.area_m2 > 0
    assert 0 < reference.battery.min_soc < 1


# ---------------------------------------------------------------- the ticket's two cases


def test_flat_calm_no_sun_matches_the_hand_calculation(car):
    pytest.importorskip("pvlib")
    # 90 km/h (25 m/s) for 1 km on the flat, no wind, no sun, sea level at 25 °C:
    #   air     101325 / (287.05 * 298.15)         = 1.183925 kg/m3
    #   drag    0.5 * 1.183925 * 0.10 * 25^2       = 36.99766 N
    #   rolling 0.006 * 260 * 9.81                 = 15.30360 N
    #   out     (36.99766 + 15.30360) * 1000 / 0.95 = 55053.96 J = 15.29277 Wh, in 40 s
    #   battery -15.29277 / 0.97                   = -15.76574 Wh
    e = segment_energy_wh(car, 1000.0, 25.0, poa_w_m2=0.0, temp_air_c=25.0)
    assert e.time_s == pytest.approx(40.0)
    assert e.out_wh == pytest.approx(15.29277, abs=1e-5)
    assert e.in_wh == 0
    assert e.battery_wh == pytest.approx(-15.76574, abs=1e-5)


def test_zero_speed_is_only_the_sun(car):
    pytest.importorskip("pvlib")
    # Parked for an hour on a slope in a 5 m/s wind: nothing goes to the wheels, and the array,
    # cooled only by the wind, charges the battery.
    e = energy_wh(car, 3600.0, 0.0, poa_w_m2=800.0, temp_air_c=25.0, headwind_ms=5.0, grade=0.03)
    cell_c = 25.0 + 800.0 / (ARRAY_U0_W_M2K + ARRAY_U1_W_S_M3K * 5.0)
    sun_wh = 800.0 * 4.0 * 0.24 * (1 - 0.0029 * (cell_c - 25.0))
    assert e.out_wh == 0
    assert e.in_wh == pytest.approx(sun_wh)
    assert e.battery_wh == pytest.approx(sun_wh * 0.97)


# ---------------------------------------------------------------- power out


def test_air_density_falls_with_heat_and_altitude():
    assert air_density_kg_m3(25.0) == pytest.approx(RHO_25C)
    assert air_density_kg_m3(20.0, altitude_m=580.0) == pytest.approx(1.1236, abs=1e-4)  # Alice Springs
    assert air_density_kg_m3(35.0) < air_density_kg_m3(15.0)
    assert air_density_kg_m3(25.0, pressure_pa=90_000.0) == pytest.approx(90_000.0 / (287.05 * 298.15))


def test_aero_power_grows_with_the_cube_of_speed(car):
    p_10 = aero_force_n(car, 10.0, 0.0, RHO_25C) * 10.0
    p_20 = aero_force_n(car, 20.0, 0.0, RHO_25C) * 20.0
    assert p_20 / p_10 == pytest.approx(8.0)


def test_headwind_hurts_and_tailwind_helps(car):
    calm = wheel_power_w(car, 25.0, 0.0, 0.0, RHO_25C)
    assert wheel_power_w(car, 25.0, 5.0, 0.0, RHO_25C) > calm
    assert wheel_power_w(car, 25.0, -5.0, 0.0, RHO_25C) < calm
    assert aero_force_n(car, 5.0, -10.0, RHO_25C) < 0  # a tailwind faster than the car pushes it


def test_a_parked_car_needs_no_power(car):
    assert wheel_power_w(car, 0.0, 8.0, 0.05, RHO_25C) == 0


def test_thinner_air_at_altitude_saves_energy(car):
    pytest.importorskip("pvlib")
    sea_level = segment_energy_wh(car, 1000.0, 25.0, 0.0, 20.0)
    alice = segment_energy_wh(car, 1000.0, 25.0, 0.0, 20.0, altitude_m=580.0)
    assert alice.out_wh < sea_level.out_wh


def test_regen_on_a_steep_descent_is_capped(car):
    wheel_w = wheel_power_w(car, 30.0, 0.0, -0.08, RHO_25C)  # -8 % at 108 km/h: about -4 kW
    assert wheel_w < -MAX_REGEN_W
    assert drivetrain_power_w(car, wheel_w) == pytest.approx(-MAX_REGEN_W)
    assert drivetrain_power_w(car, wheel_w, max_regen_w=10_000.0) == pytest.approx(wheel_w * 0.95)
    assert drivetrain_power_w(car, wheel_w, max_regen_w=0.0) == 0


def test_gentle_descent_regen_is_wheel_power_times_efficiency(car):
    wheel_w = wheel_power_w(car, 25.0, 0.0, -0.03, RHO_25C)
    assert -MAX_REGEN_W < wheel_w * 0.95 < 0
    assert drivetrain_power_w(car, wheel_w) == pytest.approx(wheel_w * 0.95)


# ---------------------------------------------------------------- battery


def test_battery_efficiency_applies_once_to_the_net(car):
    # 800 W from the array, 1000 W to the motor: the battery covers the 200 W, plus its discharge loss.
    assert battery_power_w(car, 800.0, 1000.0) == pytest.approx(-200.0 / 0.97)
    # A surplus goes in with the charge loss.
    assert battery_power_w(car, 1000.0, 800.0) == pytest.approx(200.0 * 0.97)
    # Array power that goes straight to the motor never passes through the battery.
    assert battery_power_w(car, 800.0, 800.0) == 0


def test_a_segment_is_energy_over_its_length_divided_by_the_speed(car):
    pytest.importorskip("pvlib")
    segment = segment_energy_wh(car, 2000.0, 20.0, 700.0, 30.0, headwind_ms=2.0, grade=0.01)
    stretch = energy_wh(car, 100.0, 20.0, 700.0, 30.0, headwind_ms=2.0, grade=0.01)
    assert segment.time_s == pytest.approx(100.0)
    assert segment.battery_wh == pytest.approx(stretch.battery_wh)


def test_same_time_constant_speed_beats_increasing_speed(car):
    pytest.importorskip("pvlib")
    ramp = np.array([65, 80, 95, 105, 110]) / 3.6
    v_const = equal_time_speed(SEGMENTS, list(ramp))
    lengths = np.array([s.length_m for s in SEGMENTS])
    grades = np.array([s.grade for s in SEGMENTS])
    winds = np.array([s.headwind_ms for s in SEGMENTS])

    const = segment_energy_wh(car, lengths, v_const, 0.0, 25.0, headwind_ms=winds, grade=grades)
    ramped = segment_energy_wh(car, lengths, ramp, 0.0, 25.0, headwind_ms=winds, grade=grades)
    assert const.time_s.sum() == pytest.approx(ramped.time_s.sum())
    assert ramped.out_wh.sum() > const.out_wh.sum()


def test_whole_route_in_one_call_matches_segment_by_segment(car):
    pytest.importorskip("pvlib")
    lengths = np.array([2000.0, 3000.0, 1500.0, 2500.0])
    grades = np.array([0.0, 0.01, -0.06, 0.02])
    winds = np.array([0.0, 2.0, -1.0, 3.0])
    sun = np.array([800.0, 600.0, 0.0, 950.0])
    temps = np.array([25.0, 30.0, 18.0, 35.0])

    together = segment_energy_wh(car, lengths, 25.0, sun, temps, headwind_ms=winds, grade=grades)
    for i in range(len(lengths)):
        one = segment_energy_wh(
            car, lengths[i], 25.0, sun[i], temps[i], headwind_ms=winds[i], grade=grades[i]
        )
        assert together.out_wh[i] == pytest.approx(one.out_wh)
        assert together.in_wh[i] == pytest.approx(one.in_wh)
        assert together.battery_wh[i] == pytest.approx(one.battery_wh)

    # Segments x speeds in one call, as the optimiser will ask.
    grid = segment_energy_wh(car, lengths[:, None], np.array([15.0, 25.0, 30.0])[None, :], 800.0, 25.0)
    assert grid.battery_wh.shape == (4, 3)


def test_rejects_a_segment_without_a_positive_speed(car):
    with pytest.raises(ValueError, match="> 0"):
        segment_energy_wh(car, 1000.0, 0.0, 800.0, 25.0)
    with pytest.raises(ValueError, match=">= 0"):
        energy_wh(car, 60.0, -1.0, 800.0, 25.0)


# ---------------------------------------------------------------- power in (pvlib)


def test_hot_cells_give_less_power(car):
    rated_w = 800.0 * 4.0 * 0.24
    assert array_power_w(car, 800.0) == pytest.approx(rated_w)  # at 25 °C
    assert array_power_w(car, 800.0, 45.0) == pytest.approx(rated_w * (1 - 0.0029 * 20))
    assert array_power_w(car, -5.0) == 0


def test_driving_cools_the_cells(car):
    pytest.importorskip("pvlib")
    parked_c = cell_temperature_c(800.0, 25.0, air_speed_ms=1.0)
    driving_c = cell_temperature_c(800.0, 25.0, air_speed_ms=25.0)
    assert parked_c == pytest.approx(25.0 + 800.0 / (ARRAY_U0_W_M2K + ARRAY_U1_W_S_M3K))
    assert 25.0 < driving_c < parked_c
    assert cell_temperature_c(0.0, 18.0, 5.0) == pytest.approx(18.0)  # in the dark: the air

    parked = energy_wh(car, 3600.0, 0.0, 800.0, 25.0, headwind_ms=1.0)
    driving = energy_wh(car, 3600.0, 25.0, 800.0, 25.0, headwind_ms=1.0)
    assert driving.in_wh > parked.in_wh


def test_flat_array_at_noon_gets_the_beam_at_the_sun_angle():
    pytest.importorskip("pvlib")
    # At solar noon the zenith is latitude + declination: 23.70° + 11.2° (24 August) = 34.9°.
    poa = poa_irradiance_w_m2(NOON, *ALICE_SPRINGS, ghi_w_m2=838.0, dni_w_m2=900.0, dhi_w_m2=100.0)
    assert poa == pytest.approx(900.0 * math.cos(math.radians(23.70 + 11.2)) + 100.0, rel=1e-3)


def test_without_dni_and_dhi_a_flat_array_gets_the_ghi():
    pytest.importorskip("pvlib")
    assert poa_irradiance_w_m2(NOON, *ALICE_SPRINGS, ghi_w_m2=700.0) == pytest.approx(700.0)


def test_no_beam_from_a_sun_below_the_horizon():
    pytest.importorskip("pvlib")
    midnight = pd.Timestamp("2027-08-24 14:30", tz="UTC")  # 00:00 local
    assert poa_irradiance_w_m2(midnight, *ALICE_SPRINGS, 0.0, dni_w_m2=500.0, dhi_w_m2=0.0) == pytest.approx(
        0.0
    )


def test_tilting_the_array_to_a_low_sun_catches_more():
    pytest.importorskip("pvlib")
    # 07:45 local: the sun is low in the east, so a flat array gets little of the beam (static charging).
    morning = pd.Timestamp("2027-08-24 22:15", tz="UTC")
    zenith, azimuth = sun_position(morning, *ALICE_SPRINGS)
    assert zenith[0] > 70
    sky = {"ghi_w_m2": 150.0, "dni_w_m2": 500.0, "dhi_w_m2": 60.0}
    flat = poa_irradiance_w_m2(morning, *ALICE_SPRINGS, **sky)
    facing = poa_irradiance_w_m2(morning, *ALICE_SPRINGS, **sky, tilt_deg=zenith[0], azimuth_deg=azimuth[0])
    assert facing > 3 * flat


def test_sun_position_takes_one_place_per_time():
    pytest.importorskip("pvlib")
    times = pd.DatetimeIndex(["2027-08-24 03:07", "2027-08-24 05:00", "2027-08-25 00:30"], tz="UTC")
    lats = np.array([-12.46, -23.70, -34.93])  # Darwin, Alice Springs, Adelaide
    lons = np.array([130.84, 133.87, 138.62])
    zenith, azimuth = sun_position(times, lats, lons)
    for i in range(len(times)):
        one_zenith, one_azimuth = sun_position(times[i], lats[i], lons[i])
        assert zenith[i] == pytest.approx(one_zenith[0])
        assert azimuth[i] == pytest.approx(one_azimuth[0])


def test_refuses_times_without_a_timezone_and_half_a_sky():
    with pytest.raises(ValueError, match="timezone"):
        poa_irradiance_w_m2(pd.Timestamp("2027-08-24 12:37"), *ALICE_SPRINGS, ghi_w_m2=700.0)
    with pytest.raises(ValueError, match="DNI and DHI"):
        poa_irradiance_w_m2(NOON, *ALICE_SPRINGS, ghi_w_m2=700.0, dni_w_m2=800.0)


def test_baseline_solar_energy_keeps_its_simple_form(car):
    # The flat-array form the AI baselines score (evaluate/baselines.py) is unchanged.
    assert solar_energy_wh(car, 800.0, 3600.0) == pytest.approx(800.0 * 4.0 * 0.24)
    assert solar_energy_wh(car, 800.0, 1800.0, temp_c=45.0) == pytest.approx(384.0 * (1 - 0.0029 * 20))
    ghi = pd.Series([0.0, 500.0], index=pd.date_range("2025-08-24", periods=2, freq="h", tz="UTC"))
    assert isinstance(solar_energy_wh(car, ghi, 3600.0), pd.Series)  # the nowcast lines it up by time
