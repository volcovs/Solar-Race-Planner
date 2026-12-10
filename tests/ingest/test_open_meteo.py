from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest

from solar_race_planner.ingest.open_meteo import (
    DEFAULT_MODELS,
    MODEL_METADATA_DOMAINS,
    OUTPUT_COLUMNS,
    WEATHER_VARIABLES,
    OpenMeteoClient,
    Resolution,
    RoutePoint,
)

DEFAULT_RUN_EPOCHS: dict[str, int] = {
    "ecmwf_ifs": 1795003200,  # 2026-11-18T12:00:00Z
    "ecmwf_ifs025": 1795003200,
    "ncep_gfs013": 1794981600,  # 2026-11-18T06:00:00Z
    "dwd_icon_global_native": 1795003200,
    "ukmo_global_deterministic_10km": 1794981600,
}


def _make_location_payload(
    lat: float,
    lon: float,
    *,
    models: list[str] | None = None,
    resolution: str = "hourly",
    times: list[str] | None = None,
    missing_vars_by_model: dict[str, set[str]] | None = None,
    empty_models: set[str] | None = None,
) -> dict[str, object]:
    step_times = times or ["2026-11-18T00:00", "2026-11-18T01:00"]
    n = len(step_times)
    req_models = models or list(DEFAULT_MODELS)
    missing_map = missing_vars_by_model or {}
    empty_set = empty_models or set()

    block: dict[str, object] = {"time": step_times}
    for m_idx, model_name in enumerate(req_models):
        missing_vars = missing_map.get(model_name, set())
        for v_idx, var in enumerate(WEATHER_VARIABLES, start=1):
            key = var if len(req_models) == 1 else f"{var}_{model_name}"
            if model_name in empty_set or var in missing_vars:
                block[key] = [None] * n
            else:
                block[key] = [float(m_idx * 100 + v_idx * 10 + t) for t in range(n)]

    return {
        "latitude": lat,
        "longitude": lon,
        "utc_offset_seconds": 0,
        "timezone": "GMT",
        resolution: block,
    }


def _mock_open_meteo_handler(
    request: httpx.Request,
    *,
    missing_vars_by_model: dict[str, set[str]] | None = None,
    empty_models: set[str] | None = None,
    run_epochs: dict[str, int] | None = None,
) -> httpx.Response:
    if request.url.path.endswith("/static/meta.json"):
        domain = request.url.path.split("/data/")[1].split("/static/meta.json")[0]
        epochs = DEFAULT_RUN_EPOCHS if run_epochs is None else run_epochs
        if domain not in epochs:
            return httpx.Response(404)
        return httpx.Response(200, json={"last_run_initialisation_time": epochs[domain]})

    assert request.url.params["wind_speed_unit"] == "ms"
    lats = [float(v) for v in request.url.params["latitude"].split(",")]
    lons = [float(v) for v in request.url.params["longitude"].split(",")]
    models = request.url.params["models"].split(",")
    resolution = "minutely_15" if "minutely_15" in request.url.params else "hourly"

    items = [
        _make_location_payload(
            lat,
            lon,
            models=models,
            resolution=resolution,
            missing_vars_by_model=missing_vars_by_model,
            empty_models=empty_models,
        )
        for lat, lon in zip(lats, lons, strict=True)
    ]
    payload: object = items[0] if len(items) == 1 else items
    return httpx.Response(200, json=payload)


def test_fetch_forecast_default_models_and_provenance(tmp_path: Path) -> None:
    points = [
        RoutePoint(point_id="darwin", lat=-12.4634, lon=130.8456),
        RoutePoint(point_id="alice", lat=-23.6980, lon=133.8807),
    ]
    http_client = httpx.Client(transport=httpx.MockTransport(_mock_open_meteo_handler))

    with OpenMeteoClient(cache_dir=tmp_path, http_client=http_client) as client:
        df = client.fetch_forecast(points, forecast_days=2)

    assert list(df.columns) == list(OUTPUT_COLUMNS)
    # 2 points x 4 default models x 2 hourly steps
    assert len(df) == 16
    assert set(df["point_id"]) == {"darwin", "alice"}
    assert set(df["model"]) == set(DEFAULT_MODELS)
    assert (df["step_minutes"] == 60).all()
    assert str(df["time_utc"].dtype) == "datetime64[s, UTC]"
    assert str(df["model_run_utc"].dtype) == "datetime64[s, UTC]"
    assert str(df["issue_time_utc"].dtype) == "datetime64[s, UTC]"
    assert df["model_run_utc"].notna().all()
    assert df["request_url"].str.contains("api.open-meteo.com/v1/forecast").all()


def test_fetch_forecast_rejects_retired_bom_access_global(tmp_path: Path) -> None:
    points = [RoutePoint(point_id="p1", lat=-12.46, lon=130.84)]
    with OpenMeteoClient(cache_dir=tmp_path) as client:
        with pytest.raises(ValueError, match="bom_access_global.*retired on 2025-06-26"):
            client.fetch_forecast(points, models=["ecmwf_ifs", "bom_access_global"])


def test_fetch_forecast_rejects_string_or_empty_models(tmp_path: Path) -> None:
    points = [RoutePoint(point_id="p1", lat=-12.46, lon=130.84)]
    with OpenMeteoClient(cache_dir=tmp_path) as client:
        with pytest.raises(TypeError, match="sequence of model names"):
            client.fetch_forecast(points, models="ecmwf_ifs")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="At least one weather model"):
            client.fetch_forecast(points, models=[])


def test_fetch_forecast_clips_negative_irradiance_to_zero(tmp_path: Path) -> None:
    # Models report e.g. -1 W/m² at night; that is no light, and the contract (WX-08) rejects it.
    # Other variables keep their sign: -3 °C stays -3.
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/static/meta.json"):
            return _mock_open_meteo_handler(request)
        payload = _make_location_payload(-12.46, 130.84, models=["ecmwf_ifs"])
        block = payload["hourly"]
        block["shortwave_radiation"] = [-1.0, 5.0]
        block["direct_normal_irradiance"] = [-0.5, None]
        block["temperature_2m"] = [-3.0, 20.0]
        return httpx.Response(200, json=payload)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    points = [RoutePoint(point_id="p1", lat=-12.46, lon=130.84)]
    with OpenMeteoClient(cache_dir=tmp_path, http_client=http_client) as client:
        df = client.fetch_forecast(points, models=["ecmwf_ifs"])

    assert df.shortwave_radiation.tolist() == [0.0, 5.0]
    assert df.direct_normal_irradiance.iloc[0] == 0.0 and np.isnan(df.direct_normal_irradiance.iloc[1])
    assert df.temperature_2m.tolist() == [-3.0, 20.0]


def test_fetch_forecast_missing_variables_become_nan_with_warning(tmp_path: Path) -> None:
    # Simulate UKMO lacking direct_normal_irradiance and diffuse_radiation in Australia.
    missing = {"ukmo_seamless": {"direct_normal_irradiance", "diffuse_radiation"}}
    http_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: _mock_open_meteo_handler(req, missing_vars_by_model=missing)
        )
    )
    points = [RoutePoint(point_id="p1", lat=-12.46, lon=130.84)]

    with OpenMeteoClient(cache_dir=tmp_path, http_client=http_client) as client:
        with pytest.warns(UserWarning, match="ukmo_seamless.*direct_normal_irradiance"):
            df = client.fetch_forecast(points, models=["ecmwf_ifs", "ukmo_seamless"])

    ukmo_df = df[df["model"] == "ukmo_seamless"]
    ecmwf_df = df[df["model"] == "ecmwf_ifs"]

    assert len(ukmo_df) == 2
    # Missing variables must be NaN, never 0.
    assert ukmo_df["direct_normal_irradiance"].isna().all()
    assert ukmo_df["diffuse_radiation"].isna().all()
    assert not np.isclose(ukmo_df["direct_normal_irradiance"].fillna(-1.0), 0.0).any()
    assert ukmo_df["shortwave_radiation"].notna().all()
    assert ecmwf_df["direct_normal_irradiance"].notna().all()


def test_fetch_forecast_empty_model_keeps_nan_rows_and_warns(tmp_path: Path) -> None:
    http_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: _mock_open_meteo_handler(req, empty_models={"ukmo_seamless"})
        )
    )
    points = [RoutePoint(point_id="p1", lat=-12.46, lon=130.84)]

    with OpenMeteoClient(cache_dir=tmp_path, http_client=http_client) as client:
        with pytest.warns(UserWarning, match="ukmo_seamless.*no weather data"):
            df = client.fetch_forecast(points, models=["ecmwf_ifs", "ukmo_seamless"])

    ukmo_df = df[df["model"] == "ukmo_seamless"]
    assert len(ukmo_df) == 2
    assert ukmo_df[list(WEATHER_VARIABLES)].isna().all().all()


def test_fetch_forecast_handles_missing_metadata_gracefully(tmp_path: Path) -> None:
    http_client = httpx.Client(
        transport=httpx.MockTransport(lambda req: _mock_open_meteo_handler(req, run_epochs={}))
    )
    points = [RoutePoint(point_id="p1", lat=-12.46, lon=130.84)]

    with OpenMeteoClient(cache_dir=tmp_path, http_client=http_client) as client:
        with pytest.warns(UserWarning, match="Could not fetch run metadata"):
            df = client.fetch_forecast(points, models=["ecmwf_ifs"])

    assert len(df) == 2
    assert df["model_run_utc"].isna().all()
    assert str(df["model_run_utc"].dtype) == "datetime64[s, UTC]"


def test_fetch_forecast_handles_single_point_and_minutely_15(tmp_path: Path) -> None:
    points = [RoutePoint(point_id=0, lat=-12.4634, lon=130.8456)]
    http_client = httpx.Client(transport=httpx.MockTransport(_mock_open_meteo_handler))

    with OpenMeteoClient(cache_dir=tmp_path, http_client=http_client) as client:
        df = client.fetch_forecast(points, models=["ecmwf_ifs"], resolution="minutely_15")

    assert len(df) == 2
    assert (df["point_id"] == "0").all()
    assert (df["step_minutes"] == 15).all()
    assert (df["model"] == "ecmwf_ifs").all()


def test_fetch_forecast_empty_points_makes_no_requests_and_is_lazy(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _mock_open_meteo_handler(request)

    cache_dir = tmp_path / "lazy_cache"
    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    with OpenMeteoClient(cache_dir=cache_dir, http_client=http_client) as client:
        assert not cache_dir.exists()
        df = client.fetch_forecast([])

    assert calls == 0
    assert not cache_dir.exists()
    assert df.empty
    assert list(df.columns) == list(OUTPUT_COLUMNS)


def test_fetch_forecast_batches_and_paces_requests_within_weight_limit(tmp_path: Path) -> None:
    forecast_calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal forecast_calls
        if not request.url.path.endswith("/static/meta.json"):
            forecast_calls += 1
        return _mock_open_meteo_handler(request)

    # 240 points x 4 models -> 4 batches of 60 points (weight = 60 * 4 = 240 per batch).
    # With max_weight_per_minute = 480, delay between batches = 60 * (240 / 480) = 30.0s.
    points = [
        RoutePoint(point_id=f"km_{i * 10}", lat=-12.5 - i * 0.07, lon=130.8 + i * 0.02) for i in range(240)
    ]
    http_client = httpx.Client(transport=httpx.MockTransport(handler))

    with OpenMeteoClient(
        cache_dir=tmp_path,
        max_weight_per_minute=480.0,
        http_client=http_client,
        sleep_fn=sleeps.append,
    ) as client:
        df = client.fetch_forecast(points)

    assert forecast_calls == 4
    assert forecast_calls <= 5
    assert sleeps == [30.0, 30.0, 30.0]
    assert df["point_id"].nunique() == 240
    assert len(df) == 240 * 4 * 2


def test_fetch_forecast_retries_on_429_and_5xx_with_capped_backoff(tmp_path: Path) -> None:
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.url.path.endswith("/static/meta.json"):
            return _mock_open_meteo_handler(request)
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "999"})
        if attempts == 2:
            return httpx.Response(503)
        return _mock_open_meteo_handler(request)

    points = [RoutePoint(point_id="p1", lat=-12.46, lon=130.84)]
    http_client = httpx.Client(transport=httpx.MockTransport(handler))

    with OpenMeteoClient(
        cache_dir=tmp_path,
        http_client=http_client,
        backoff_base_seconds=0.5,
        max_retry_delay_seconds=10.0,
        sleep_fn=sleeps.append,
    ) as client:
        df = client.fetch_forecast(points, models=["ecmwf_ifs"])

    assert attempts == 3
    assert sleeps == [10.0, 1.0]
    assert len(df) == 2


def test_fetch_forecast_uses_disk_cache_and_respects_ttl(tmp_path: Path) -> None:
    forecast_calls = 0
    current_time = datetime(2026, 11, 18, 12, 0, 0, tzinfo=UTC)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal forecast_calls
        if not request.url.path.endswith("/static/meta.json"):
            forecast_calls += 1
        return _mock_open_meteo_handler(request)

    points = [
        RoutePoint(point_id="p1", lat=-12.46, lon=130.84),
        RoutePoint(point_id="p2", lat=-14.47, lon=132.26),
    ]
    http_client = httpx.Client(transport=httpx.MockTransport(handler))

    with OpenMeteoClient(
        cache_dir=tmp_path,
        cache_ttl_seconds=1800.0,
        http_client=http_client,
        now_fn=lambda: current_time,
    ) as client:
        df1 = client.fetch_forecast(points, models=["ecmwf_ifs"], use_cache=True)
        current_time += timedelta(minutes=15)
        df2 = client.fetch_forecast(points, models=["ecmwf_ifs"], use_cache=True)
        current_time += timedelta(minutes=45)
        df3 = client.fetch_forecast(points, models=["ecmwf_ifs"], use_cache=True)

    assert forecast_calls == 2
    pd.testing.assert_frame_equal(df1, df2)
    assert (df3["issue_time_utc"] > df1["issue_time_utc"]).all()


def test_metadata_domains_cover_all_default_models() -> None:
    for model_name in DEFAULT_MODELS:
        assert model_name in MODEL_METADATA_DOMAINS


@pytest.mark.parametrize(
    "points", [[], [RoutePoint(point_id="p1", lat=-12.46, lon=130.84)]], ids=["empty", "one_point"]
)
def test_fetch_forecast_rejects_invalid_resolution(tmp_path: Path, points: list[RoutePoint]) -> None:
    with OpenMeteoClient(cache_dir=tmp_path) as client:
        with pytest.raises(ValueError, match="Unsupported resolution"):
            client.fetch_forecast(points, resolution="daily")  # type: ignore[arg-type]


@pytest.mark.live
@pytest.mark.parametrize(("resolution", "step_minutes"), [("hourly", 60), ("minutely_15", 15)])
def test_live_open_meteo_returns_multi_model_variables(
    tmp_path: Path, resolution: Resolution, step_minutes: int
) -> None:
    points = [
        RoutePoint(point_id="darwin", lat=-12.4634, lon=130.8456),
        RoutePoint(point_id="alice", lat=-23.6980, lon=133.8807),
    ]
    with OpenMeteoClient(cache_dir=tmp_path) as client:
        df = client.fetch_forecast(points, resolution=resolution, forecast_days=2, use_cache=False)

    rows_per_point_model = 2 * 24 * 60 // step_minutes

    assert list(df.columns) == list(OUTPUT_COLUMNS)
    assert set(df["point_id"]) == {"darwin", "alice"}
    assert set(df["model"]) == set(DEFAULT_MODELS)
    assert (df.groupby(["point_id", "model"]).size() == rows_per_point_model).all()
    assert (df["step_minutes"] == step_minutes).all()


def test_cached_batch_preserves_original_model_run_time(tmp_path: Path) -> None:
    meta_calls = 0
    forecast_calls = 0
    current_time = datetime(2026, 11, 18, 12, 0, 0, tzinfo=UTC)
    run_epoch = 1794981600  # 2026-11-18T06:00:00Z

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal meta_calls, forecast_calls
        if request.url.path.endswith("/static/meta.json"):
            meta_calls += 1
            return httpx.Response(200, json={"last_run_initialisation_time": run_epoch})
        forecast_calls += 1
        return _mock_open_meteo_handler(request, run_epochs={"ecmwf_ifs": run_epoch})

    points = [RoutePoint(point_id="p1", lat=-12.46, lon=130.84)]
    http_client = httpx.Client(transport=httpx.MockTransport(handler))

    with OpenMeteoClient(
        cache_dir=tmp_path,
        cache_ttl_seconds=1800.0,
        http_client=http_client,
        now_fn=lambda: current_time,
    ) as client:
        df1 = client.fetch_forecast(points, models=["ecmwf_ifs"], use_cache=True)

        # Server publishes a newer model run while the cached forecast batch is still valid.
        run_epoch = 1795003200  # 2026-11-18T12:00:00Z
        current_time += timedelta(minutes=15)
        df2 = client.fetch_forecast(points, models=["ecmwf_ifs"], use_cache=True)

        # After TTL expires, both forecast and run time refresh together.
        current_time += timedelta(minutes=45)
        df3 = client.fetch_forecast(points, models=["ecmwf_ifs"], use_cache=True)

    assert forecast_calls == 2
    assert meta_calls == 2  # No metadata call on cache hit
    pd.testing.assert_frame_equal(df1, df2)
    assert (df2["model_run_utc"] == pd.Timestamp(1794981600, unit="s", tz="UTC")).all()
    assert (df3["model_run_utc"] == pd.Timestamp(1795003200, unit="s", tz="UTC")).all()
