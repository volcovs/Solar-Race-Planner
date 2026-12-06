"""Weather on segments at arrival time, on a small hand-made forecast"""

import time

import numpy as np
import pandas as pd
import pytest

from solar_race_planner.ingest.interpolate import SegmentWeather, interpolate

# Three forecast points 10 km apart; segments every km from 0 to 30.
POINTS = pd.DataFrame({"point_id": ["km_0000.0", "km_0010.0", "km_0020.0"], "km": [0.0, 10.0, 20.0]})
SEGMENTS = pd.DataFrame(
    {"segment_id": np.arange(30), "km_start": np.arange(30.0), "km_end": np.arange(1.0, 31.0)}
)
STEPS = pd.to_datetime(["2025-08-24T00:00", "2025-08-24T01:00", "2025-08-24T02:00"], utc=True)


def forecast(model: str = "ecmwf_ifs", **overrides) -> pd.DataFrame:
    """temperature = 10 × point index + hour; GHI = 100 × hour (the hour's end); wind from 90°."""
    rows = []
    for p, point_id in enumerate(POINTS.point_id):
        for h, t in enumerate(STEPS):
            rows.append(
                {
                    "point_id": point_id,
                    "time_utc": t,
                    "step_minutes": 60,
                    "shortwave_radiation": 100.0 * h,
                    "direct_normal_irradiance": np.nan,  # a variable this model does not give
                    "diffuse_radiation": 50.0,
                    "wind_speed_10m": 5.0,
                    "wind_direction_10m": 90.0,
                    "wind_gusts_10m": 8.0,
                    "temperature_2m": 10.0 * p + h,
                    "cloud_cover": 0.0,
                    "model": model,
                    "model_run_utc": STEPS[0],
                    "issue_time_utc": STEPS[0],
                    "request_url": "https://example",
                }
            )
    table = pd.DataFrame(rows)
    for column, values in overrides.items():
        table[column] = values
    return table


def at(segment_ids, times, table=None, **kwargs) -> pd.DataFrame:
    return interpolate(
        table if table is not None else forecast(), POINTS, SEGMENTS, segment_ids, times, **kwargs
    )


def t(hhmm: str) -> pd.Timestamp:
    return pd.Timestamp(f"2025-08-24T{hhmm}", tz="UTC")


def test_a_segment_is_placed_at_its_middle():
    rows = at([9, 10], [t("01:00")] * 2)  # segments 9–10 km and 10–11 km

    assert rows.km.tolist() == [9.5, 10.5]
    assert rows.temperature_2m.tolist() == pytest.approx([9.5 + 1, 10.5 + 1])  # 10 per 10 km, + 1 h


def test_on_a_forecast_step_the_step_value_comes_back():
    rows = at([0, 0, 0], [t("00:00"), t("01:00"), t("02:00")])  # km 0.5

    assert rows.temperature_2m.tolist() == pytest.approx([0.5, 1.5, 2.5])


def test_linear_in_time_between_steps():
    row = at([5], [t("00:30")]).iloc[0]  # km 5.5: 0.55 of the way from point 0 to point 1

    assert row.temperature_2m == pytest.approx(5.5 + 0.5)  # 10 × 0.55 + half an hour


def test_between_two_points_the_nearer_one_counts_more():
    rows = at([2, 7, 12], [t("01:00")] * 3)  # km 2.5, 7.5, 12.5

    assert rows.temperature_2m.tolist() == pytest.approx([2.5 + 1, 7.5 + 1, 12.5 + 1])


def test_irradiance_sits_in_the_middle_of_its_step():
    # GHI at 01:00 is the mean of 00:00–01:00, so it belongs at 00:30.
    rows = at([0, 0, 0], [t("00:30"), t("01:30"), t("01:00")])

    assert rows.shortwave_radiation.tolist() == pytest.approx([100.0, 200.0, 150.0])


def test_gusts_sit_in_the_middle_of_their_step_too():
    # Open-Meteo's gust at 01:00 is the maximum over 00:00–01:00.
    table = forecast()
    table["wind_gusts_10m"] = table.time_utc.dt.hour * 10.0

    rows = at([0, 0], [t("00:30"), t("01:30")], table)

    assert rows.wind_gusts_10m.tolist() == pytest.approx([10.0, 20.0])


def test_before_the_first_step_the_first_value_is_held_and_marked():
    row = at([5], [pd.Timestamp("2025-08-23T22:00", tz="UTC")]).iloc[0]

    assert row.temperature_2m == pytest.approx(5.5)  # hour 0 at km 5.5
    assert row.shortwave_radiation == pytest.approx(0.0)
    assert row.extrapolated


def test_after_the_last_step_the_last_value_is_held_and_marked():
    row = at([5], [t("05:00")]).iloc[0]

    assert row.temperature_2m == pytest.approx(5.5 + 2)
    assert row.shortwave_radiation == pytest.approx(200.0)
    assert row.extrapolated


def test_inside_the_forecast_nothing_is_marked():
    assert not at([5, 6], [t("00:00"), t("02:00")]).extrapolated.any()


def test_beyond_the_last_point_its_value_is_held():
    row = at([25], [t("01:00")]).iloc[0]  # km 25.5, past the point at km 20

    assert row.temperature_2m == pytest.approx(20 + 1)


def test_wind_direction_across_north_averages_to_north_not_south():
    table = forecast()
    table["wind_direction_10m"] = np.where(table.point_id == "km_0000.0", 350.0, 10.0)

    row = at([4], [t("01:00")], table).iloc[0]  # km 4.5: between the 350° and 10° points

    assert min(row.wind_direction_10m, 360 - row.wind_direction_10m) < 3.0  # about 0°, never ~180°


def test_wind_direction_across_north_in_time():
    table = forecast()
    table["wind_direction_10m"] = np.where(table.time_utc == STEPS[0], 350.0, 10.0)

    row = at([0], [t("00:30")], table).iloc[0]

    assert min(row.wind_direction_10m, 360 - row.wind_direction_10m) < 3.0


def test_a_variable_the_model_lacks_stays_missing():
    rows = at([5], [t("01:00")])

    assert rows.direct_normal_irradiance.isna().all()
    assert rows.diffuse_radiation.notna().all()


def test_quantile_columns_are_interpolated_too():
    table = forecast()
    table["shortwave_radiation_p10"] = table.shortwave_radiation * 0.5

    row = at([0], [t("01:00")], table).iloc[0]

    assert row.shortwave_radiation_p10 == pytest.approx(75.0)


def test_the_result_has_the_forecast_names_the_energy_model_reads():
    rows = at([3], [t("01:00")])

    expected = {"segment_id", "time_utc", "km", "extrapolated", "shortwave_radiation", "temperature_2m"}
    assert expected <= set(rows.columns)
    assert "model_run_utc" not in rows.columns and "request_url" not in rows.columns


def test_one_model_at_a_time():
    both = pd.concat([forecast("ecmwf_ifs"), forecast("gfs_seamless", temperature_2m=99.0)])

    with pytest.raises(ValueError, match="pick one"):
        at([0], [t("01:00")], both)
    assert at([0], [t("01:00")], both, model="gfs_seamless").temperature_2m.iloc[0] == 99.0
    with pytest.raises(ValueError, match="no forecast from model"):
        at([0], [t("01:00")], both, model="icon_seamless")


def test_bad_inputs_are_refused():
    with pytest.raises(ValueError, match="arrival times"):
        at([0, 1], [t("01:00")])
    with pytest.raises(ValueError, match="unknown segment"):
        at([999], [t("01:00")])


def test_naive_times_are_taken_as_utc():
    naive = at([5], [pd.Timestamp("2025-08-24T00:30")])

    assert naive.temperature_2m.iloc[0] == pytest.approx(at([5], [t("00:30")]).temperature_2m.iloc[0])


def test_many_calls_are_fast_once_built():
    weather = SegmentWeather(forecast(), POINTS, SEGMENTS)
    ids = np.tile(np.arange(30), 1000)  # 30,000 lookups, about a whole route
    times = pd.Series(np.full(len(ids), t("01:15")))

    start = time.perf_counter()
    rows = weather.interpolate(ids, times)
    elapsed = time.perf_counter() - start

    assert len(rows) == 30_000
    assert elapsed < 0.5
