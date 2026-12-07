"""The forecast file contract (WX-08): one Parquet per forecast issue, and a validator for it.

The weather, model and backend teams work in parallel; a fixed format, checked on every file, lets
them do that without breaking each other. The schema is in `docs/data-contracts.md`
(`data/forecasts/forecast_<issue_time>.parquet`); `SCHEMAS` below is the same, as code.

- `write_forecast(forecast, out_dir)` validates the table and writes
  `forecast_<issue_time>.parquet` (the oldest `issue_time_utc` in it, so its age is never
  understated), with the contract version in the file's metadata. It writes a temporary file and
  renames it only once complete, so a reader never sees half a forecast.
- `validate(table, version)` / `validate_file(path)` list every schema error; the CLI exits
  non-zero on any. A file names its version in its metadata; one without it is checked as the
  current version. Versions 1 and 2 files are still accepted (old readers keep working).

Run:
    python -m solar_race_planner.ingest.forecast_contract validate data/forecasts/forecast_*.parquet
    python -m solar_race_planner.ingest.forecast_contract sample --out /tmp/forecasts   # for CI
"""

import argparse
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

CONTRACT = "forecast"
VERSION = 3
METADATA_KEY = b"solar_race_planner.contract"
FILE_PATTERN = "forecast_{issue:%Y%m%dT%H%M%SZ}.parquet"
QUANTILES = ("p10", "p50", "p90")


@dataclass(frozen=True)
class Column:
    name: str
    kind: str  # "string", "int", "float" or "time" (UTC timestamp)
    required: bool = True  # must be present
    nullable: bool = False  # may hold missing values
    low: float | None = None  # allowed range, inclusive, for numbers
    high: float | None = None
    allowed: tuple = ()  # allowed values, if any


WEATHER = (
    Column("shortwave_radiation", "float", nullable=True, low=0, high=1500),  # GHI, W/m²
    Column("direct_normal_irradiance", "float", nullable=True, low=0, high=1500),  # DNI, W/m²
    Column("diffuse_radiation", "float", nullable=True, low=0, high=1500),  # DHI, W/m²
    Column("wind_speed_10m", "float", nullable=True, low=0, high=100),  # m/s
    Column("wind_direction_10m", "float", nullable=True, low=0, high=360),  # degrees, from
    Column("wind_gusts_10m", "float", nullable=True, low=0, high=150),  # m/s
    Column("temperature_2m", "float", nullable=True, low=-60, high=60),  # °C
    Column("cloud_cover", "float", nullable=True, low=0, high=100),  # %
)
_V1 = (
    Column("point_id", "string"),
    Column("time_utc", "time"),
    Column("step_minutes", "int", allowed=(15, 60)),
    *WEATHER,
    Column("model", "string"),
    Column("issue_time_utc", "time"),
    Column("request_url", "string"),
)
_V2 = (*_V1[:-2], Column("model_run_utc", "time", nullable=True), *_V1[-2:])
# WX-04: ensemble P10/P50/P90 next to the deterministic values, hourly, from the ensemble named in
# `ensemble_model`. All optional and nullable (models without an ensemble, 15-minute rows, uncovered times).
ENSEMBLE_QUANTILES = (
    ("ghi", 0, 1500),  # W/m²; P10 is the pessimistic side
    ("wind_speed", 0, 100),  # m/s
    ("headwind", -100, 100),  # m/s, + against the car; P90 is the pessimistic side
)
_ENSEMBLE = (
    Column("ensemble_model", "string", required=False, nullable=True),
    Column("ensemble_issue_time_utc", "time", required=False, nullable=True),
    Column("n_members_ghi", "int", required=False, nullable=True, low=0, high=1000),
    Column("n_members_wind", "int", required=False, nullable=True, low=0, high=1000),
    *(
        Column(f"{base}_{q}", "float", required=False, nullable=True, low=low, high=high)
        for base, low, high in ENSEMBLE_QUANTILES
        for q in QUANTILES
    ),
)
_V3 = (*_V2, *_ENSEMBLE)
OPTIONAL = (Column("km", "float", required=False, low=0, high=10_000),)  # historical files (WX-05)
SCHEMAS: dict[int, tuple[Column, ...]] = {1: _V1 + OPTIONAL, 2: _V2 + OPTIONAL, 3: _V3 + OPTIONAL}
KEY = ("point_id", "time_utc", "model")  # one row per


def schema(version: int = VERSION) -> dict[str, Column]:
    """The columns of a contract version, by name."""
    if version not in SCHEMAS:
        raise ValueError(f"unknown forecast contract version {version}; known: {sorted(SCHEMAS)}")
    return {c.name: c for c in SCHEMAS[version]}


def _quantile_column(name: str, columns: dict[str, Column]) -> Column | None:
    """`<weather variable>_p10|_p50|_p90`: optional, nullable, the variable's range."""
    match = re.fullmatch(rf"(.+)_({'|'.join(QUANTILES)})", name)
    base = columns.get(match.group(1)) if match else None
    if base is None or base not in WEATHER:
        return None
    return Column(name, "float", required=False, nullable=True, low=base.low, high=base.high)


def validate(table: pd.DataFrame, version: int = VERSION) -> list[str]:
    """Every way the table breaks the contract; empty when it is valid."""
    columns = schema(version)
    errors = []
    if table.empty:
        errors.append("no rows")
    for column in columns.values():
        if column.required and column.name not in table:
            errors.append(f"missing column {column.name!r}")
    for name in table.columns:
        column = columns.get(name) or _quantile_column(name, columns)
        if column is None:
            errors.append(f"unknown column {name!r} (not in contract v{version})")
            continue
        errors += _check_column(table[name], column)
    if all(k in table for k in KEY) and table.duplicated(list(KEY)).any():
        errors.append(f"{int(table.duplicated(list(KEY)).sum())} duplicate rows for {KEY}")
    errors += _check_quantile_order(table)
    return errors


def _check_column(values: pd.Series, column: Column) -> list[str]:
    name, errors = column.name, []
    if column.kind == "time":
        if not isinstance(values.dtype, pd.DatetimeTZDtype) or str(values.dtype.tz) != "UTC":
            return [f"{name}: must be a UTC timestamp, is {values.dtype}"]
    elif column.kind == "string":
        if not (pd.api.types.is_string_dtype(values) or pd.api.types.is_object_dtype(values)):
            return [f"{name}: must be text, is {values.dtype}"]
        if values.dropna().map(lambda v: not isinstance(v, str)).any():
            return [f"{name}: must be text, holds other values"]
    elif column.kind == "int":
        if not pd.api.types.is_integer_dtype(values):
            return [f"{name}: must be whole numbers, is {values.dtype}"]
    elif column.kind == "float":
        if not pd.api.types.is_numeric_dtype(values) or pd.api.types.is_bool_dtype(values):
            return [f"{name}: must be numbers, is {values.dtype}"]
    missing = int(values.isna().sum())
    if missing and not column.nullable:
        errors.append(f"{name}: {missing} missing values")
    present = values.dropna()
    if column.allowed and not present.isin(column.allowed).all():
        bad = sorted(set(present[~present.isin(column.allowed)].tolist()))[:5]
        errors.append(f"{name}: values {bad} not in {list(column.allowed)}")
    if column.kind in ("int", "float") and len(present):
        numbers = present.astype(float)
        if not np.isfinite(numbers).all():
            errors.append(f"{name}: infinite values")
        low = column.low if column.low is not None else -np.inf
        high = column.high if column.high is not None else np.inf
        outside = numbers[np.isfinite(numbers) & ((numbers < low) | (numbers > high))]
        if len(outside):
            errors.append(
                f"{name}: {len(outside)} values outside {column.low}..{column.high} "
                f"(e.g. {outside.iloc[0]:g}); check the units"
            )
    return errors


def _check_quantile_order(table: pd.DataFrame) -> list[str]:
    errors = []
    for base in [*(c.name for c in WEATHER), *(b for b, _, _ in ENSEMBLE_QUANTILES)]:
        names = [f"{base}_{q}" for q in QUANTILES]
        if not all(n in table for n in names):
            continue
        p10, p50, p90 = (pd.to_numeric(table[n], errors="coerce") for n in names)
        wrong = int(((p10 > p50) | (p50 > p90)).sum())
        if wrong:
            errors.append(f"{base}: {wrong} rows with p10 > p50 or p50 > p90")
    return errors


def file_version(path: Path) -> int:
    """The contract version a file names in its metadata; the current one if it names none."""
    metadata = pq.read_schema(path).metadata or {}
    label = metadata.get(METADATA_KEY, f"{CONTRACT}/{VERSION}".encode()).decode()
    name, _, number = label.partition("/")
    if name != CONTRACT or not number.isdigit():
        raise ValueError(f"{path}: not a {CONTRACT} file ({label!r})")
    return int(number)


def validate_file(path: Path) -> list[str]:
    try:
        version = file_version(path)
        return validate(pd.read_parquet(path), version)
    except (OSError, ValueError, pa.ArrowException) as error:
        return [f"cannot read: {error}"]


def write_forecast(forecast: pd.DataFrame, out_dir: Path) -> Path:
    """Validate the forecast and write it as `forecast_<issue_time>.parquet`; refuses a bad one."""
    errors = validate(forecast)
    if errors:
        raise ValueError("forecast breaks the contract:\n  " + "\n  ".join(errors))
    issue = forecast.issue_time_utc.min()
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / FILE_PATTERN.format(issue=issue)
    table = pa.Table.from_pandas(forecast, preserve_index=False)
    metadata = {**(table.schema.metadata or {}), METADATA_KEY: f"{CONTRACT}/{VERSION}".encode()}
    tmp = path.with_name(f".{path.name}.tmp")
    pq.write_table(table.replace_schema_metadata(metadata), tmp)
    os.replace(tmp, path)  # atomic: readers see the old file or the whole new one
    return path


def sample_forecast(issue: pd.Timestamp | None = None, ensemble: bool = False) -> pd.DataFrame:
    """A small valid forecast (2 points, 2 models, 6 hours), for CI and tests.

    With `ensemble=True` the `ecmwf_ifs` rows also carry ensemble quantiles (v3); `gfs_seamless` rows
    have none, as a model without an ensemble would."""
    issue = (issue or pd.Timestamp("2025-08-24T00:00", tz="UTC")).as_unit("s")
    times = pd.date_range(issue, periods=6, freq="h", tz="UTC").as_unit("s")
    rows = [
        {
            "point_id": point,
            "time_utc": t,
            "step_minutes": 60,
            "shortwave_radiation": 100.0 * h,
            "direct_normal_irradiance": np.nan if model == "gfs_seamless" else 150.0 * h,
            "diffuse_radiation": 40.0,
            "wind_speed_10m": 5.5,
            "wind_direction_10m": 120.0,
            "wind_gusts_10m": 9.0,
            "temperature_2m": 22.0 + h,
            "cloud_cover": 10.0,
            "model": model,
            "model_run_utc": issue - pd.Timedelta(hours=4),
            "issue_time_utc": issue,
            "request_url": "https://api.open-meteo.com/v1/forecast?sample",
        }
        for point in ("km_0000.0", "km_0015.0")
        for model in ("ecmwf_ifs", "gfs_seamless")
        for h, t in enumerate(times)
    ]
    table = pd.DataFrame(rows)
    table["model_run_utc"] = table.model_run_utc.astype("datetime64[s, UTC]")
    if ensemble:
        has = table.model == "ecmwf_ifs"
        table["ensemble_model"] = table.model.map({"ecmwf_ifs": "ecmwf_ifs025_ensemble"})
        table["ensemble_issue_time_utc"] = pd.Series(issue, index=table.index).where(has)
        for name in ("n_members_ghi", "n_members_wind"):
            table[name] = pd.Series(51, index=table.index, dtype="Int32").where(has)
        spread = {"ghi": (0.8, 1.0, 1.2), "wind_speed": (0.7, 1.0, 1.3), "headwind": (0.5, 1.0, 1.5)}
        base_value = {
            "ghi": table.shortwave_radiation,
            "wind_speed": table.wind_speed_10m,
            "headwind": pd.Series(3.0, index=table.index),
        }
        for base, factors in spread.items():
            for q, factor in zip(QUANTILES, factors, strict=True):
                table[f"{base}_{q}"] = (base_value[base] * factor).where(has)
    return table


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="The forecast file contract.")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("validate", help="check files; exits 1 if any breaks the contract")
    check.add_argument("files", nargs="+", type=Path)
    sample = commands.add_parser("sample", help="write a small valid forecast file")
    sample.add_argument("--out", type=Path, required=True)
    sample.add_argument("--ensemble", action="store_true", help="include the ensemble quantile columns (v3)")
    args = parser.parse_args(argv)

    if args.command == "sample":
        print(f"Wrote {write_forecast(sample_forecast(ensemble=args.ensemble), args.out)}")
        return
    failed = 0
    for path in args.files:
        errors = validate_file(path)
        if errors:
            failed += 1
            print(f"FAIL {path}")
            for error in errors:
                print(f"  {error}")
        else:
            print(f"ok   {path} (v{file_version(path)})")
    if failed:
        print(f"{failed} of {len(args.files)} files break the forecast contract")
        sys.exit(1)


if __name__ == "__main__":
    main()
