"""The forecast file contract: writer and validator"""

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from solar_race_planner.ingest.forecast_contract import (
    METADATA_KEY,
    VERSION,
    file_version,
    main,
    sample_forecast,
    schema,
    validate,
    validate_file,
    write_forecast,
)
from solar_race_planner.ingest.open_meteo import OUTPUT_COLUMNS


def test_the_schema_matches_the_live_client_columns():
    assert [name for name, column in schema().items() if column.required] == list(OUTPUT_COLUMNS)


def test_a_good_forecast_has_no_errors():
    assert validate(sample_forecast()) == []


def test_missing_values_are_fine_in_weather_columns():
    table = sample_forecast()  # gfs_seamless has no DNI: NaN
    assert table.direct_normal_irradiance.isna().any()
    assert validate(table) == []


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda t: t.drop(columns="shortwave_radiation"), "missing column 'shortwave_radiation'"),
        (
            lambda t: t.rename(columns={"shortwave_radiation": "shortwave_radation"}),
            "unknown column 'shortwave_radation'",
        ),
        (lambda t: t.assign(point_id=None), "point_id: 24 missing values"),
        (lambda t: t.assign(issue_time_utc=pd.NaT), "issue_time_utc"),
        (lambda t: t.assign(time_utc=t.time_utc.dt.tz_localize(None)), "time_utc: must be a UTC timestamp"),
        (
            lambda t: t.assign(time_utc=t.time_utc.dt.tz_convert("Australia/Darwin")),
            "must be a UTC timestamp",
        ),
        (lambda t: t.assign(step_minutes=30), "step_minutes: values [30] not in [15, 60]"),
        (lambda t: t.assign(step_minutes=60.0), "step_minutes: must be whole numbers"),
        (lambda t: t.assign(temperature_2m=t.temperature_2m + 273.15), "temperature_2m: 24 values outside"),
        (lambda t: t.assign(wind_speed_10m=t.wind_speed_10m * 3.6 * 10), "wind_speed_10m"),
        (lambda t: t.assign(wind_direction_10m=-5.0), "wind_direction_10m"),
        (lambda t: t.assign(cloud_cover=np.inf), "cloud_cover: infinite values"),
        (lambda t: t.assign(shortwave_radiation="high"), "shortwave_radiation: must be numbers"),
        (lambda t: pd.concat([t, t.iloc[:1]]), "1 duplicate rows"),
        (lambda t: t.iloc[:0], "no rows"),
    ],
)
def test_each_schema_error_is_reported(change, error):
    errors = validate(change(sample_forecast()))

    assert any(error in e for e in errors), errors


def test_optional_km_and_quantile_columns_are_allowed():
    table = sample_forecast().assign(
        km=0.0, shortwave_radiation_p10=50.0, shortwave_radiation_p50=60.0, shortwave_radiation_p90=70.0
    )

    assert validate(table) == []


def test_quantiles_out_of_order_are_reported():
    table = sample_forecast().assign(
        shortwave_radiation_p10=80.0, shortwave_radiation_p50=60.0, shortwave_radiation_p90=70.0
    )

    assert any("p10 > p50" in e for e in validate(table))


def test_a_quantile_of_an_unknown_variable_is_unknown():
    assert any("unknown column 'snow_p10'" in e for e in validate(sample_forecast().assign(snow_p10=1.0)))


def test_version_1_files_still_pass_without_model_run_utc():
    old = sample_forecast().drop(columns="model_run_utc")

    assert validate(old, version=1) == []
    assert any("missing column 'model_run_utc'" in e for e in validate(old))  # not as version 2


def test_the_writer_names_the_file_by_its_oldest_issue_time(tmp_path):
    table = sample_forecast()
    table.loc[0, "issue_time_utc"] = table.issue_time_utc.iloc[0] - pd.Timedelta(minutes=20)  # a cached batch

    path = write_forecast(table, tmp_path)

    assert path.name == "forecast_20250823T234000Z.parquet"
    assert validate_file(path) == []
    assert file_version(path) == VERSION
    pd.testing.assert_frame_equal(pd.read_parquet(path), table.reset_index(drop=True), check_dtype=False)


def test_one_file_per_issue(tmp_path):
    write_forecast(sample_forecast(pd.Timestamp("2025-08-24T00:00", tz="UTC")), tmp_path)
    write_forecast(sample_forecast(pd.Timestamp("2025-08-24T06:00", tz="UTC")), tmp_path)

    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "forecast_20250824T000000Z.parquet",
        "forecast_20250824T060000Z.parquet",
    ]


def test_the_writer_refuses_a_bad_forecast_and_leaves_nothing(tmp_path):
    with pytest.raises(ValueError, match="breaks the contract"):
        write_forecast(sample_forecast().assign(step_minutes=30), tmp_path)

    assert not tmp_path.exists() or not any(tmp_path.iterdir())


def test_a_file_of_another_kind_or_version_is_reported(tmp_path):
    path = tmp_path / "forecast_x.parquet"
    table = pa.Table.from_pandas(sample_forecast(), preserve_index=False)
    pq.write_table(table.replace_schema_metadata({METADATA_KEY: b"forecast/9"}), path)

    assert any("unknown forecast contract version 9" in e for e in validate_file(path))
    assert any("cannot read" in e for e in validate_file(tmp_path / "missing.parquet"))


def test_the_cli_exits_non_zero_on_a_bad_file(tmp_path, capsys):
    good = write_forecast(sample_forecast(), tmp_path)
    bad = tmp_path / "bad.parquet"
    sample_forecast().assign(cloud_cover=250.0).to_parquet(bad)

    main(["validate", str(good)])  # no exit: valid
    with pytest.raises(SystemExit) as stopped:
        main(["validate", str(good), str(bad)])

    assert stopped.value.code == 1
    out = capsys.readouterr().out
    assert "ok   " in out and "FAIL" in out and "cloud_cover" in out


def test_the_cli_writes_a_valid_sample(tmp_path):
    main(["sample", "--out", str(tmp_path)])

    (path,) = tmp_path.glob("forecast_*.parquet")
    assert validate_file(path) == []
