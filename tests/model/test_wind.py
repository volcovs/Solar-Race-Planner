import math

import numpy as np
import pytest

from solar_race_planner.model.wind import (
    WORLDCOVER_Z0_M,
    car_wind,
    dominant_worldcover_class,
    headwind_crosswind,
    wind_at_height,
    z0_from_class_mix,
)


def test_wind_from_south_is_a_headwind_for_a_car_driving_south():
    # The case the ticket asks for: "from 180" blows towards the north.
    head, cross = headwind_crosswind(10.0, wind_from_deg=180.0, heading_deg=180.0)
    assert head == pytest.approx(10.0)
    assert cross == pytest.approx(0.0, abs=1e-9)


def test_wind_from_north_is_a_tailwind_for_a_car_driving_south():
    head, cross = headwind_crosswind(10.0, wind_from_deg=0.0, heading_deg=180.0)
    assert head == pytest.approx(-10.0)
    assert cross == pytest.approx(0.0, abs=1e-9)


def test_wind_from_the_west_is_a_crosswind_from_the_right_for_a_car_driving_south():
    head, cross = headwind_crosswind(10.0, wind_from_deg=270.0, heading_deg=180.0)
    assert head == pytest.approx(0.0, abs=1e-9)
    assert cross == pytest.approx(10.0)


def test_angles_wrap_around_north():
    head, cross = headwind_crosswind(10.0, wind_from_deg=10.0, heading_deg=350.0)
    assert head == pytest.approx(10.0 * math.cos(math.radians(20.0)))
    assert cross == pytest.approx(10.0 * math.sin(math.radians(20.0)))


def test_no_change_at_forecast_height():
    assert wind_at_height(8.0, z0_m=0.03, height_m=10.0) == pytest.approx(8.0)


def test_shrubland_halves_the_wind_at_one_metre():
    # ln(1 / 0.1) / ln(10 / 0.1) = 0.5
    assert wind_at_height(10.0, z0_m=0.1, height_m=1.0) == pytest.approx(5.0)


def test_rougher_ground_means_less_wind_at_the_car():
    water, grass, shrubs = wind_at_height(10.0, np.array([0.0002, 0.03, 0.1]))
    assert water > grass > shrubs > 0


def test_very_rough_ground_stays_positive():
    # z0 >= car height would make ln(h / z0) <= 0; it is capped instead.
    assert wind_at_height(10.0, z0_m=1.5, height_m=1.0) > 0


def test_non_positive_z0_is_rejected():
    with pytest.raises(ValueError):
        wind_at_height(10.0, z0_m=0.0)


def test_works_on_arrays_along_the_route():
    head, cross = car_wind(
        speed_10m_ms=np.array([10.0, 10.0, 10.0]),
        wind_from_deg=np.array([180.0, 0.0, 270.0]),
        z0_m=np.array([0.1, 0.1, 0.1]),
        heading_deg=np.array([180.0, 180.0, 180.0]),
    )
    np.testing.assert_allclose(head, [5.0, -5.0, 0.0], atol=1e-9)
    np.testing.assert_allclose(cross, [0.0, 0.0, 5.0], atol=1e-9)


def test_worldcover_lookup_table_covers_all_v200_classes():
    assert set(WORLDCOVER_Z0_M) == {10, 20, 30, 40, 50, 60, 70, 80, 90, 95, 100}
    assert all(z0 > 0 for z0 in WORLDCOVER_Z0_M.values())
    assert WORLDCOVER_Z0_M[60] == pytest.approx(0.005)
    assert WORLDCOVER_Z0_M[30] == pytest.approx(0.03)
    assert WORLDCOVER_Z0_M[20] == pytest.approx(0.1)


def test_z0_from_class_mix_uses_log_average_not_arithmetic_mean():
    # Equal parts grassland (0.03 m) and tree cover (0.8 m) -> geometric mean sqrt(0.024)
    mix = {"30": 50.0, "10": 50.0, "0": 20.0}  # "0" (nodata) is ignored
    expected = math.sqrt(0.03 * 0.8)
    assert z0_from_class_mix(mix) == pytest.approx(expected)
    assert expected < (0.03 + 0.8) / 2  # strictly smaller than arithmetic mean


def test_z0_from_class_mix_rejects_empty_or_unknown_classes():
    with pytest.raises(ValueError):
        z0_from_class_mix({"0": 10.0, "999": 5.0})


def test_dominant_worldcover_class_picks_highest_weight_and_ignores_nodata():
    assert dominant_worldcover_class({"0": 99.0, "20": 40.0, "30": 35.0}) == 20
    assert dominant_worldcover_class({10: 10.0, 30: 10.0}) == 10
    assert dominant_worldcover_class({}) is None
