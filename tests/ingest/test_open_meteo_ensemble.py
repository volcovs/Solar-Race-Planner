import warnings
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest

from solar_race_planner.ingest.open_meteo import WEATHER_VARIABLES, OpenMeteoClient, RoutePoint
from solar_race_planner.ingest.open_meteo_ensemble import (
    ATTACHED_COLUMNS,
    DEFAULT_ENSEMBLE_MODELS,
    ENSEMBLE_VARIABLES,
    OUTPUT_COLUMNS,
    attach_quantiles,
    estimate_ensemble_weight,
    headwind_ms,
    point_headings,
    quantile_frame,
    reduce_members,
    resolve_model_suffixes,
    split_member_columns,
)

ECMWF, GEFS = DEFAULT_ENSEMBLE_MODELS
TIMES = ["2026-11-18T00:00", "2026-11-18T01:00"]


def _ensemble_block(
    models: list[str],
    *,
    n_members: dict[str, int] | None = None,
    direction: float = 90.0,
    missing: dict[str, set[str]] | None = None,
) -> dict[str, object]:
    """Member k (0 = control) has GHI k * 10 + step, wind speed 4 m/s from `direction`."""
    counts = n_members or {}
    gaps = missing or {}
    block: dict[str, object] = {"time": TIMES}
    for model_name in models:
        for var in ENSEMBLE_VARIABLES:
            for member in range(counts.get(model_name, 11)):
                tag = "" if member == 0 else f"_member{member:02d}"
                suffix = f"_{model_name}" if len(models) > 1 else ""
                if var in gaps.get(model_name, set()):
                    values: list[float | None] = [None, None]
                elif var == "shortwave_radiation":
                    values = [member * 10.0 + t for t in range(2)]
                elif var == "wind_speed_10m":
                    values = [4.0, 4.0]
                else:
                    values = [direction, direction]
                block[f"{var}{tag}{suffix}"] = values
    return block


def _handler(request: httpx.Request, **kwargs: object) -> httpx.Response:
    assert request.url.host == "ensemble-api.open-meteo.com"
    assert request.url.params["wind_speed_unit"] == "ms"
    assert request.url.params["hourly"] == ",".join(ENSEMBLE_VARIABLES)
    n_points = len(request.url.params["latitude"].split(","))
    models = request.url.params["models"].split(",")
    items = [{"hourly": _ensemble_block(models, **kwargs)} for _ in range(n_points)]  # type: ignore[arg-type]
    return httpx.Response(200, json=items[0] if n_points == 1 else items)


def _client(tmp_path: Path, **kwargs: object) -> OpenMeteoClient:
    http_client = httpx.Client(transport=httpx.MockTransport(_handler))
    return OpenMeteoClient(cache_dir=tmp_path, http_client=http_client, **kwargs)  # type: ignore[arg-type]


# --- pure helpers -------------------------------------------------------------------------------


def test_reduce_members_known_quantiles() -> None:
    values = np.arange(1.0, 12.0).reshape(11, 1)  # 1..11
    quantiles, n_valid = reduce_members(values)
    assert quantiles[:, 0].tolist() == [2.0, 6.0, 10.0]
    assert n_valid.tolist() == [11]


def test_reduce_members_ignores_nan_members_and_needs_min_members() -> None:
    values = np.arange(1.0, 12.0).reshape(11, 1)
    values[:5] = np.nan
    quantiles, n_valid = reduce_members(values, min_members=10)
    assert np.isnan(quantiles).all()
    assert n_valid.tolist() == [6]
    quantiles, _ = reduce_members(values, min_members=6)
    assert quantiles[1, 0] == 8.5  # median of 6..11


def test_reduce_members_rejects_non_2d_and_handles_no_members() -> None:
    with pytest.raises(ValueError, match="2-D"):
        reduce_members(np.arange(3.0))
    quantiles, n_valid = reduce_members(np.empty((0, 4)))
    assert quantiles.shape == (3, 4) and np.isnan(quantiles).all()
    assert n_valid.tolist() == [0, 0, 0, 0]


def test_headwind_sign_convention() -> None:
    speed = np.array([5.0])
    assert headwind_ms(speed, np.array([90.0]), 90.0)[0] == pytest.approx(5.0)  # from the east, driving east
    assert headwind_ms(speed, np.array([270.0]), 90.0)[0] == pytest.approx(-5.0)  # tailwind
    assert headwind_ms(speed, np.array([0.0]), 90.0)[0] == pytest.approx(0.0, abs=1e-9)  # crosswind
    assert np.isnan(headwind_ms(speed, np.array([np.nan]), 90.0)).all()


def test_point_headings_uses_circular_mean() -> None:
    points = pd.DataFrame({"point_id": ["a", "b"], "first_segment_id": [0, 2], "last_segment_id": [1, 3]})
    segments = pd.DataFrame({"segment_id": range(4), "heading_deg": [350.0, 10.0, 90.0, 90.0]})
    headings = point_headings(points, segments)
    assert headings["a"] == pytest.approx(0.0, abs=1e-6) or headings["a"] == pytest.approx(360.0)
    assert headings["b"] == pytest.approx(90.0)


def test_split_member_columns_and_suffix_resolution() -> None:
    block = {
        "time": TIMES,
        f"shortwave_radiation_{GEFS}": [1, 2],
        f"shortwave_radiation_member01_{GEFS}": [1, 2],
        "wind_speed_10m_member03": [1, 2],
    }
    grouped = split_member_columns(block, ENSEMBLE_VARIABLES)
    assert set(grouped["shortwave_radiation"][GEFS]) == {0, 1}
    assert set(grouped["wind_speed_10m"][None]) == {3}
    assert resolve_model_suffixes({GEFS}, [ECMWF, GEFS]) == {GEFS: GEFS}
    assert resolve_model_suffixes({"icon_seamless_eps"}, ["dwd_icon_seamless_eps", GEFS]) == {
        "icon_seamless_eps": "dwd_icon_seamless_eps"
    }
    with pytest.raises(ValueError, match="Cannot match"):
        resolve_model_suffixes({"mystery"}, [ECMWF, GEFS])


def test_estimate_ensemble_weight_matches_measured_call() -> None:
    # Measured on open-meteo.com: 1 point, 3 models, 3 variables, 7 days = 36.6 calls.
    one = estimate_ensemble_weight(n_points=1, n_models=3, n_variables=3, forecast_days=7)
    ten = estimate_ensemble_weight(n_points=10, n_models=2, n_variables=3, forecast_days=7)
    assert one == pytest.approx(36.6)
    assert ten == pytest.approx(244.0)


# --- client -------------------------------------------------------------------------------------


def test_fetch_ensemble_quantiles_values_columns_and_headwind(tmp_path: Path) -> None:
    points = [RoutePoint("p1", -12.46, 130.84), RoutePoint("p2", -14.47, 132.26)]
    with _client(tmp_path) as client:
        df = client.fetch_ensemble_quantiles(points, headings={"p1": 90.0, "p2": 270.0})

    assert list(df.columns) == list(OUTPUT_COLUMNS)
    assert len(df) == 2 * 2 * 2  # points x models x steps
    assert set(df["model"]) == {ECMWF, GEFS}
    assert (df["step_minutes"] == 60).all()
    assert str(df["time_utc"].dtype) == "datetime64[s, UTC]"
    assert str(df["issue_time_utc"].dtype) == "datetime64[s, UTC]"
    assert df["request_url"].str.contains("ensemble-api.open-meteo.com/v1/ensemble").all()
    assert (df["n_members_ghi"] == 11).all() and (df["n_members_wind"] == 11).all()

    first = df[(df["point_id"] == "p1") & (df["model"] == ECMWF)].sort_values("time_utc")
    # Members 0..10 -> GHI 0, 10, ..., 100 (+ step): P10 = 10, P50 = 50, P90 = 90.
    assert first["ghi_p10"].tolist() == [10.0, 11.0]
    assert first["ghi_p50"].tolist() == [50.0, 51.0]
    assert first["ghi_p90"].tolist() == [90.0, 91.0]
    assert first["wind_speed_p50"].tolist() == [4.0, 4.0]
    # Wind from 90° and heading 90° = headwind; heading 270° = tailwind.
    assert first["headwind_p90"].tolist() == pytest.approx([4.0, 4.0])
    second = df[df["point_id"] == "p2"]
    assert second["headwind_p90"].tolist() == pytest.approx([-4.0] * 4)

    assert (df["ghi_p10"] <= df["ghi_p50"]).all() and (df["ghi_p50"] <= df["ghi_p90"]).all()
    assert (df["headwind_p10"] <= df["headwind_p50"]).all()
    assert (df["headwind_p50"] <= df["headwind_p90"]).all()


def test_fetch_ensemble_quantiles_single_model_uses_unsuffixed_columns(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        df = client.fetch_ensemble_quantiles(
            [RoutePoint(0, -12.46, 130.84)], models=[ECMWF], headings={"0": 90.0}
        )
    assert len(df) == 2 and (df["model"] == ECMWF).all()
    assert df["ghi_p50"].tolist() == [50.0, 51.0]


def test_fetch_ensemble_quantiles_without_heading_leaves_headwind_nan(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        df = client.fetch_ensemble_quantiles([RoutePoint("p1", -12.46, 130.84)], models=[ECMWF])
    assert df[["headwind_p10", "headwind_p50", "headwind_p90"]].isna().all().all()
    assert df["wind_speed_p50"].notna().all()


def test_fetch_ensemble_quantiles_too_few_members_gives_nan(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _handler(request, n_members={ECMWF: 5})

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    with OpenMeteoClient(cache_dir=tmp_path, http_client=http_client) as client:
        df = client.fetch_ensemble_quantiles([RoutePoint("p1", -12.46, 130.84)], models=[ECMWF])
    assert (df["n_members_ghi"] == 5).all()
    assert df[["ghi_p10", "ghi_p50", "ghi_p90"]].isna().all().all()


def test_fetch_ensemble_quantiles_clip_negative_members_to_zero(tmp_path: Path) -> None:
    # Members 0-4 say -20 W/m² at the first step (no light): read as 0, so the P10 is 0, not -20.
    def handler(request: httpx.Request) -> httpx.Response:
        block = _ensemble_block([ECMWF])
        for member in range(5):
            tag = "" if member == 0 else f"_member{member:02d}"
            block[f"shortwave_radiation{tag}"] = [-20.0, 1.0]
        return httpx.Response(200, json={"hourly": block})

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    with OpenMeteoClient(cache_dir=tmp_path, http_client=http_client) as client:
        df = client.fetch_ensemble_quantiles([RoutePoint("p1", -12.46, 130.84)], models=[ECMWF])
    assert df.ghi_p10.iloc[0] == 0.0
    assert (df[["ghi_p10", "ghi_p50", "ghi_p90"]] >= 0).all().all()


def test_fetch_ensemble_quantiles_missing_variable_is_nan_with_warning(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _handler(request, missing={GEFS: {"shortwave_radiation"}})

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    with OpenMeteoClient(cache_dir=tmp_path, http_client=http_client) as client:
        with pytest.warns(UserWarning, match=f"{GEFS}.*shortwave_radiation"):
            df = client.fetch_ensemble_quantiles([RoutePoint("p1", -12.46, 130.84)], headings={"p1": 90.0})
    gefs = df[df["model"] == GEFS]
    assert gefs["ghi_p50"].isna().all() and (gefs["n_members_ghi"] == 0).all()
    assert not np.isclose(gefs["ghi_p50"].fillna(-1.0), 0.0).any()  # NaN, never 0
    assert gefs["headwind_p90"].notna().all()
    assert df[df["model"] == ECMWF]["ghi_p50"].notna().all()


def test_fetch_ensemble_quantiles_rejects_unknown_column_suffix(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        block = _ensemble_block([ECMWF, "other_ensemble"])
        return httpx.Response(200, json={"hourly": block})

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    with OpenMeteoClient(cache_dir=tmp_path, http_client=http_client) as client:
        with pytest.raises(ValueError, match="Cannot match"):
            client.fetch_ensemble_quantiles([RoutePoint("p1", -12.46, 130.84)])


def test_fetch_ensemble_quantiles_validates_models_and_empty_points(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _handler(request)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    with OpenMeteoClient(cache_dir=tmp_path / "lazy", http_client=http_client) as client:
        assert client.fetch_ensemble_quantiles([]).empty
        with pytest.raises(TypeError, match="sequence of model names"):
            client.fetch_ensemble_quantiles([RoutePoint("p", 0, 0)], models=ECMWF)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="At least one weather model"):
            client.fetch_ensemble_quantiles([RoutePoint("p", 0, 0)], models=[])
    assert calls == 0 and not (tmp_path / "lazy").exists()


def test_fetch_ensemble_quantiles_batches_by_weight_and_paces(tmp_path: Path) -> None:
    calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _handler(request)

    # 2 models x 12.2 = 24.4 per point; max 100 per minute -> 4 points per request.
    points = [RoutePoint(f"km_{i}", -12.5 - i * 0.07, 130.8 + i * 0.02) for i in range(10)]
    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    with OpenMeteoClient(
        cache_dir=tmp_path,
        max_weight_per_minute=100.0,
        http_client=http_client,
        sleep_fn=sleeps.append,
    ) as client:
        df = client.fetch_ensemble_quantiles(points)

    assert calls == 3  # 4 + 4 + 2 points
    assert sleeps == pytest.approx([60.0 * 97.6 / 100.0, 60.0 * 97.6 / 100.0])
    assert df["point_id"].nunique() == 10
    assert len(df) == 10 * 2 * 2


def test_fetch_ensemble_quantiles_uses_cache(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _handler(request)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    points = [RoutePoint("p1", -12.46, 130.84)]
    with OpenMeteoClient(cache_dir=tmp_path, http_client=http_client) as client:
        df1 = client.fetch_ensemble_quantiles(points, models=[ECMWF], headings={"p1": 90.0})
        df2 = client.fetch_ensemble_quantiles(points, models=[ECMWF], headings={"p1": 90.0})
    assert calls == 1
    pd.testing.assert_frame_equal(df1, df2)


def _forecast_block(models: list[str]) -> dict[str, object]:
    block: dict[str, object] = {"time": TIMES}
    for m_idx, model_name in enumerate(models):
        for v_idx, var in enumerate(WEATHER_VARIABLES, start=1):
            key = var if len(models) == 1 else f"{var}_{model_name}"
            block[key] = [float(m_idx * 100 + v_idx * 10 + t) for t in range(2)]
    return block


def _combined_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/static/meta.json"):
        return httpx.Response(200, json={"last_run_initialisation_time": 1795003200})
    if request.url.host == "ensemble-api.open-meteo.com":
        return _handler(request)
    n_points = len(request.url.params["latitude"].split(","))
    models = request.url.params["models"].split(",")
    items = [{"hourly": _forecast_block(models)} for _ in range(n_points)]
    return httpx.Response(200, json=items[0] if n_points == 1 else items)


def test_fetch_forecast_with_quantiles_puts_quantiles_next_to_deterministic_rows(tmp_path: Path) -> None:
    points = [RoutePoint("p1", -12.46, 130.84), RoutePoint("p2", -14.47, 132.26)]
    http_client = httpx.Client(transport=httpx.MockTransport(_combined_handler))
    with OpenMeteoClient(cache_dir=tmp_path, http_client=http_client) as client:
        with pytest.warns(UserWarning, match="no deterministic model"):
            df = client.fetch_forecast_with_quantiles(
                points, headings={"p1": 90.0, "p2": 90.0}, models=["ecmwf_ifs", "ukmo_seamless"]
            )

    assert len(df) == 2 * 2 * 2  # same rows as fetch_forecast: points x models x steps
    assert list(df.columns[-len(ATTACHED_COLUMNS) :]) == list(ATTACHED_COLUMNS)
    ecmwf = df[df["model"] == "ecmwf_ifs"].sort_values(["point_id", "time_utc"])
    assert (ecmwf["ensemble_model"] == ECMWF).all()
    assert ecmwf["ghi_p50"].tolist() == [50.0, 51.0] * 2
    assert ecmwf["headwind_p90"].tolist() == pytest.approx([4.0] * 4)
    assert ecmwf["shortwave_radiation"].notna().all()  # deterministic values untouched
    ukmo = df[df["model"] == "ukmo_seamless"]
    assert ukmo["ensemble_model"].isna().all()
    assert ukmo[["ghi_p10", "ghi_p50", "ghi_p90", "headwind_p50"]].isna().all().all()
    assert str(df["n_members_ghi"].dtype) == "Int32"
    assert ecmwf["n_members_ghi"].tolist() == [11] * 4
    assert str(df["ensemble_issue_time_utc"].dtype) == "datetime64[s, UTC]"


def test_attach_quantiles_empty_inputs_and_duplicates() -> None:
    empty = pd.DataFrame(columns=["point_id", "time_utc", "model"])
    out = attach_quantiles(empty, empty)
    assert list(out.columns) == [*empty.columns, *ATTACHED_COLUMNS] and out.empty

    when = pd.to_datetime(TIMES[:1], utc=True)
    forecast = pd.DataFrame({"point_id": ["p"], "time_utc": when, "model": "ecmwf_ifs"})
    row = {c: 1.0 for c in OUTPUT_COLUMNS}
    row.update(point_id="p", time_utc=when[0], model=ECMWF)
    dup = pd.DataFrame([row, row])
    with pytest.raises(ValueError, match="one row per"):
        attach_quantiles(forecast, dup)


def test_attach_quantiles_skips_15_minute_rows_and_uncovered_times() -> None:
    times = pd.to_datetime(["2026-11-18T00:00", "2026-11-18T01:00", "2026-11-18T02:00"], utc=True)
    forecast = pd.DataFrame(
        {
            "point_id": "p",
            "time_utc": times.append(times[:1]),
            "step_minutes": [60, 60, 60, 15],  # the last row: a 15-minute mean at the same full hour
            "model": "ecmwf_ifs",
        }
    )
    base = {c: 1.0 for c in OUTPUT_COLUMNS}
    rows = [{**base, "point_id": "p", "time_utc": t, "model": ECMWF, "step_minutes": 60} for t in times[:2]]
    quantiles = pd.DataFrame(rows).assign(issue_time_utc=pd.Timestamp("2026-11-18", tz="UTC"))

    out = attach_quantiles(forecast, quantiles)

    assert len(out) == 4
    # 02:00 is not covered by the ensemble and the 15-minute row is skipped.
    assert out["ensemble_model"].notna().tolist() == [True, True, False, False]
    assert out["ensemble_model"].dropna().eq(ECMWF).all()
    assert out["ghi_p50"].notna().tolist() == [True, True, False, False]


def test_n_members_wind_does_not_depend_on_the_heading() -> None:
    speed = np.full((11, 2), 4.0)
    direction = np.full((11, 2), 90.0)
    direction[:3, 0] = np.nan  # three members without a direction at the first step
    times = pd.DatetimeIndex(pd.to_datetime(TIMES, utc=True))
    common = {
        "point_id": "p",
        "times": times,
        "model": ECMWF,
        "ghi": np.ones((11, 2)),
        "speed": speed,
        "direction": direction,
        "min_members": 5,
        "issue_time_utc": pd.Timestamp("2026-11-18", tz="UTC"),
        "request_url": "u",
    }
    with_heading = quantile_frame(heading_deg=90.0, **common)
    without = quantile_frame(heading_deg=None, **common)

    assert with_heading["n_members_wind"].tolist() == without["n_members_wind"].tolist() == [8, 11]


@pytest.mark.live
def test_live_ensemble_members_reduce_to_ordered_quantiles(tmp_path: Path) -> None:
    points = [RoutePoint("darwin", -12.4634, 130.8456), RoutePoint("alice", -23.6980, 133.8807)]
    with OpenMeteoClient(cache_dir=tmp_path) as client:
        with warnings.catch_warnings():
            warnings.simplefilter("always")
            df = client.fetch_ensemble_quantiles(
                points, headings={"darwin": 180.0, "alice": 180.0}, forecast_days=2, use_cache=False
            )

    assert list(df.columns) == list(OUTPUT_COLUMNS)
    assert set(df["model"]) == set(DEFAULT_ENSEMBLE_MODELS)
    assert (df.groupby(["point_id", "model"]).size() == 48).all()
    assert df["n_members_ghi"].max() >= 30  # ECMWF ENS has 51 members, GEFS 31
    valid = df.dropna(subset=["ghi_p10", "ghi_p50", "ghi_p90"])
    assert not valid.empty
    assert (valid["ghi_p10"] <= valid["ghi_p50"]).all() and (valid["ghi_p50"] <= valid["ghi_p90"]).all()
    assert (valid["ghi_p10"] >= 0).all()
