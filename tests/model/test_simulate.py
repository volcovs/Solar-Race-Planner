from pathlib import Path

import pandas as pd
import pytest

from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.model import segment_net_energy_wh
from solar_race_planner.model.speed_simulator import compare_speeds, simulate_constant_speed

CAR_FILE = Path(__file__).parents[2] / "configs" / "car.reference.yaml"


@pytest.fixture(scope="module")
def car() -> CarConfig:
    return CarConfig.from_yaml(CAR_FILE)


def four_segments(length_m: float = 1000.0) -> pd.DataFrame:
    # Same length, different slopes, no wind: flat, climb, descent, steep climb.
    return pd.DataFrame(
        {
            "length_m": [length_m] * 4,
            "grade": [0.0, 0.02, -0.02, 0.04],
            "headwind_ms": [0.0] * 4,
        }
    )


def test_short_run_finishes_with_one_row_per_segment(car):
    r = simulate_constant_speed(car, four_segments(), 80)
    assert r.finished
    assert r.stop_km is None
    assert len(r.segments) == 4
    assert r.segments["km_end"].iloc[-1] == pytest.approx(4.0)


def test_uses_the_same_energy_as_the_model(car):
    # The simulator has no formulas of its own: each row matches model.py.
    segs = four_segments()
    r = simulate_constant_speed(car, segs, 80, ghi_w_m2=800.0)
    for row, seg in zip(r.segments.itertuples(), segs.itertuples(), strict=True):
        expected = segment_net_energy_wh(car, seg.length_m, 80 / 3.6, seg.headwind_ms, seg.grade, 800.0)
        assert row.net_wh == pytest.approx(expected)


def test_climbs_cost_more_than_descents(car):
    flat, climb, descent, steep = simulate_constant_speed(car, four_segments(), 80).segments["used_wh"]
    assert steep > climb > flat > descent


def test_soc_never_goes_above_full(car):
    # Downhill in full sun from a full battery: the battery takes no more.
    downhill = pd.DataFrame({"length_m": [1000.0] * 3, "grade": [-0.05] * 3, "headwind_ms": [0.0] * 3})
    r = simulate_constant_speed(car, downhill, 60, start_soc=1.0)
    assert (r.segments["soc"] <= 1.0).all()


def test_stops_where_the_battery_hits_the_floor(car):
    # No sun, 1 % above the floor: work out by hand where it must stop (on the climb).
    segs = four_segments()
    min_soc = car.battery.min_soc
    budget_wh = 0.01 * car.battery.capacity_wh  # energy above the floor
    km = 0.0
    for seg in segs.itertuples():
        net = segment_net_energy_wh(car, seg.length_m, 80 / 3.6, seg.headwind_ms, seg.grade, 0.0)
        if net >= budget_wh:
            expected_km = km + budget_wh / net * seg.length_m / 1000
            break
        budget_wh -= net
        km += seg.length_m / 1000

    r = simulate_constant_speed(car, segs, 80, start_soc=min_soc + 0.01, ghi_w_m2=0.0)
    assert not r.finished
    assert r.stop_km == pytest.approx(expected_km)
    assert r.final_soc == min_soc
    assert (r.segments["soc"] >= min_soc).all()
    assert len(r.segments) == 1  # the flat segment is driven, the stop is on the climb


def test_stop_in_the_first_segment_gives_an_empty_table(car):
    r = simulate_constant_speed(car, four_segments(), 80, start_soc=car.battery.min_soc, ghi_w_m2=0.0)
    assert r.stop_km == pytest.approx(0.0)
    assert r.segments.empty
    assert "soc" in r.segments.columns


def test_faster_empties_the_battery_sooner(car):
    # Five speeds over 4 x 50 km, no sun, battery at 30 %: all stop, the faster ones earlier.
    summary = compare_speeds(
        car, four_segments(50_000.0), [60, 70, 80, 90, 100], start_soc=0.30, ghi_w_m2=0.0
    )
    assert not summary["finished"].any()
    stops = summary["stop_km"].to_list()
    assert stops == sorted(stops, reverse=True)


def test_faster_finishes_sooner_when_the_battery_lasts(car):
    summary = compare_speeds(car, four_segments(), [60, 70, 80, 90, 100])
    assert summary["finished"].all()
    times = summary["time_min"].to_list()
    assert times == sorted(times, reverse=True)


def test_rejects_a_speed_above_the_car_maximum(car):
    with pytest.raises(ValueError):
        simulate_constant_speed(car, four_segments(), car.max_speed_kmh + 1)


def test_rejects_segments_without_the_needed_columns(car):
    with pytest.raises(ValueError):
        simulate_constant_speed(car, pd.DataFrame({"length_m": [1000.0]}), 80)


@pytest.mark.parametrize("column", ["length_m", "grade", "headwind_ms"])
def test_rejects_a_missing_value_instead_of_refilling_the_battery(car, column):
    # One NaN used to give min(1.0, NaN) = 1.0: a full battery and a "finished" run.
    segs = four_segments()
    segs.loc[1, column] = float("nan")
    with pytest.raises(ValueError, match="NaN"):
        simulate_constant_speed(car, segs, 80, start_soc=0.5)


def test_rejects_missing_sun_or_temperature(car):
    with pytest.raises(ValueError, match="NaN"):
        simulate_constant_speed(car, four_segments(), 80, ghi_w_m2=float("nan"))
    with pytest.raises(ValueError, match="NaN"):
        simulate_constant_speed(car, four_segments(), 80, temp_c=float("nan"))
