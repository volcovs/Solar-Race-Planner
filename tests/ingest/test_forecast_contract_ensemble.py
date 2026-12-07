"""WX-04: the ensemble quantile columns (contract v3) pass, and break, the forecast validator."""

from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from solar_race_planner.ingest.forecast_contract import (
    METADATA_KEY,
    VERSION,
    file_version,
    sample_forecast,
    validate,
    validate_file,
    write_forecast,
)
from solar_race_planner.ingest.open_meteo_ensemble import ATTACHED_COLUMNS, attach_quantiles, quantile_frame


def test_current_version_is_3() -> None:
    assert VERSION == 3


def test_sample_with_ensemble_columns_is_valid() -> None:
    table = sample_forecast(ensemble=True)

    assert validate(table) == []
    assert set(ATTACHED_COLUMNS) <= set(table.columns)
    # Only the model with an ensemble carries quantiles; the other keeps missing values, never 0.
    gfs = table[table.model == "gfs_seamless"]
    assert gfs[["ghi_p50", "headwind_p50", "n_members_ghi"]].isna().all().all()
    assert gfs.ensemble_model.isna().all()


def test_a_forecast_without_the_ensemble_block_is_still_valid() -> None:
    table = sample_forecast()

    assert validate(table) == []  # v3: the block is optional
    assert validate(table, version=2) == []


def test_ensemble_columns_are_an_error_in_a_v2_file() -> None:
    errors = validate(sample_forecast(ensemble=True), version=2)

    assert any("unknown column 'ghi_p10'" in e for e in errors)
    assert any("unknown column 'ensemble_model'" in e for e in errors)


def test_quantile_order_is_checked_for_ghi_wind_and_headwind() -> None:
    table = sample_forecast(ensemble=True)
    table.loc[0, "ghi_p10"] = table.loc[0, "ghi_p50"] + 1.0
    table.loc[1, "headwind_p90"] = table.loc[1, "headwind_p50"] - 1.0
    table.loc[2, "wind_speed_p50"] = table.loc[2, "wind_speed_p90"] + 1.0

    errors = validate(table)

    assert any(e.startswith("ghi: 1 rows with p10 > p50") for e in errors)
    assert any(e.startswith("headwind: 1 rows with p10 > p50") for e in errors)
    assert any(e.startswith("wind_speed: 1 rows with p10 > p50") for e in errors)


def test_ensemble_values_outside_their_range_are_errors() -> None:
    table = sample_forecast(ensemble=True)
    table.loc[0, "ghi_p90"] = 2000.0  # W/m²
    table.loc[1, "headwind_p90"] = 150.0  # m/s
    table.loc[2, "wind_speed_p10"] = -1.0
    table["n_members_ghi"] = table["n_members_ghi"].astype("Int32")
    table.loc[3, "n_members_ghi"] = -5

    errors = validate(table)

    for name in ("ghi_p90", "headwind_p90", "wind_speed_p10", "n_members_ghi"):
        assert any(e.startswith(f"{name}:") and "outside" in e for e in errors), name


def test_headwind_may_be_negative() -> None:
    table = sample_forecast(ensemble=True)
    has = table.model == "ecmwf_ifs"
    for q, value in (("p10", -6.0), ("p50", -4.0), ("p90", -2.0)):  # a tailwind all along
        table.loc[has, f"headwind_{q}"] = value

    assert validate(table) == []


def test_member_counts_must_be_whole_numbers() -> None:
    table = sample_forecast(ensemble=True)
    table["n_members_wind"] = table["n_members_wind"].astype("float64")

    assert any(e.startswith("n_members_wind: must be whole numbers") for e in validate(table))


def test_output_of_attach_quantiles_passes_the_validator() -> None:
    """What the client produces (nullable Int32, UTC seconds) is what the contract accepts."""
    forecast = sample_forecast()
    times = pd.DatetimeIndex(sorted(forecast.time_utc.unique())).as_unit("s")
    members = np.arange(11, dtype=float)[:, None] * np.ones((1, len(times)))
    issue = pd.Timestamp("2025-08-24T00:00", tz="UTC").as_unit("s")
    quantiles = pd.concat(
        [
            quantile_frame(
                point_id=point,
                times=times,
                model="ecmwf_ifs025_ensemble",
                ghi=members * 50.0,
                speed=members / 2 + 1.0,
                direction=np.full_like(members, 90.0),
                heading_deg=90.0,
                min_members=10,
                issue_time_utc=issue,
                request_url="https://ensemble-api.open-meteo.com/v1/ensemble?sample",
            )
            for point in ("km_0000.0", "km_0015.0")
        ],
        ignore_index=True,
    )

    table = attach_quantiles(forecast, quantiles)

    assert validate(table) == []
    assert table[table.model == "ecmwf_ifs"].ghi_p50.notna().all()
    assert table[table.model == "gfs_seamless"].ghi_p50.isna().all()


def test_ensemble_forecast_roundtrips_through_a_file_named_v3(tmp_path: Path) -> None:
    path = write_forecast(sample_forecast(ensemble=True), tmp_path)

    assert file_version(path) == 3
    assert validate_file(path) == []
    back = pd.read_parquet(path)
    assert back.ghi_p50.notna().sum() == (back.model == "ecmwf_ifs").sum()


def test_a_v2_file_without_the_ensemble_block_is_still_accepted(tmp_path: Path) -> None:
    table = pa.Table.from_pandas(sample_forecast(), preserve_index=False)
    metadata = {**(table.schema.metadata or {}), METADATA_KEY: b"forecast/2"}
    path = tmp_path / "forecast_old.parquet"
    pq.write_table(table.replace_schema_metadata(metadata), path)

    assert file_version(path) == 2
    assert validate_file(path) == []
