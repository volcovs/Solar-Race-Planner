import hashlib
import json
import math
import time
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Self

import httpx
import numpy as np
import pandas as pd

from solar_race_planner.ingest.open_meteo_ensemble import (
    DEFAULT_ENSEMBLE_MODELS,
    ENSEMBLE_VARIABLES,
    OPEN_METEO_ENSEMBLE_URL,
    attach_quantiles,
    estimate_ensemble_weight,
    members_matrix,
    quantile_frame,
    resolve_model_suffixes,
    split_member_columns,
)
from solar_race_planner.ingest.open_meteo_ensemble import (
    OUTPUT_COLUMNS as ENSEMBLE_OUTPUT_COLUMNS,
)

OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_METADATA_BASE_URL = "https://api.open-meteo.com/data"
MAX_REQUESTS = 5
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[3] / "data" / "forecasts" / "raw"

DEFAULT_MODELS: tuple[str, ...] = (
    "ecmwf_ifs",
    "gfs_seamless",
    "icon_seamless",
    "ukmo_seamless",
)

# Retired models that no longer produce forecasts in Open-Meteo.
RETIRED_MODELS: dict[str, str] = {
    "bom_access_global": "2025-06-26",
}

# Mapping from Open-Meteo seamless/model IDs to their primary static metadata domain.
MODEL_METADATA_DOMAINS: dict[str, str] = {
    "ecmwf_ifs": "ecmwf_ifs",
    "ecmwf_ifs025": "ecmwf_ifs025",
    "gfs_seamless": "ncep_gfs013",
    "icon_seamless": "dwd_icon_global_native",
    "ukmo_seamless": "ukmo_global_deterministic_10km",
}

WEATHER_VARIABLES: tuple[str, ...] = (
    "shortwave_radiation",
    "direct_normal_irradiance",
    "diffuse_radiation",
    "wind_speed_10m",
    "wind_direction_10m",
    "wind_gusts_10m",
    "temperature_2m",
    "cloud_cover",
)
# Irradiance can come back slightly negative (-1 W/m², ensemble members to ~-20): no light, so 0
IRRADIANCE_VARIABLES = frozenset({"shortwave_radiation", "direct_normal_irradiance", "diffuse_radiation"})

OUTPUT_COLUMNS: tuple[str, ...] = (
    "point_id",
    "time_utc",
    "step_minutes",
    *WEATHER_VARIABLES,
    "model",
    "model_run_utc",
    "issue_time_utc",
    "request_url",
)

Resolution = Literal["hourly", "minutely_15"]


@dataclass(frozen=True)
class RoutePoint:
    point_id: str | int
    lat: float
    lon: float


class OpenMeteoClient:
    """Batched, cached, multi-model Open-Meteo Forecast API client with retry and rate pacing."""

    def __init__(
        self,
        base_url: str = OPEN_METEO_FORECAST_URL,
        metadata_base_url: str = OPEN_METEO_METADATA_BASE_URL,
        cache_dir: Path | None = DEFAULT_CACHE_DIR,
        cache_ttl_seconds: float | None = 1800.0,  # 30 minutes
        max_requests: int = MAX_REQUESTS,
        max_weight_per_minute: float | None = 500.0,
        max_retries: int = 4,
        backoff_base_seconds: float = 1.0,
        max_retry_delay_seconds: float = 60.0,
        timeout_seconds: float = 30.0,
        http_client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
        ensemble_base_url: str = OPEN_METEO_ENSEMBLE_URL,
    ) -> None:
        if max_weight_per_minute is not None and max_weight_per_minute <= 0:
            raise ValueError("max_weight_per_minute must be positive")

        self.base_url = base_url
        self.ensemble_base_url = ensemble_base_url
        self.metadata_base_url = metadata_base_url.rstrip("/")
        self.cache_dir = cache_dir
        self.cache_ttl_seconds = cache_ttl_seconds
        self.max_requests = max_requests
        self.max_weight_per_minute = max_weight_per_minute
        self.max_retries = max_retries
        self.backoff_base_seconds = backoff_base_seconds
        self.max_retry_delay_seconds = max_retry_delay_seconds
        self._sleep = sleep_fn
        self._now = now_fn
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=timeout_seconds)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def fetch_forecast(
        self,
        points: Sequence[RoutePoint],
        *,
        models: Sequence[str] = DEFAULT_MODELS,
        resolution: Resolution = "hourly",
        forecast_days: int = 7,
        use_cache: bool = True,
    ) -> pd.DataFrame:
        """Fetch multi-model weather forecasts for route points in at most `max_requests` HTTP calls.

        Units: irradiance W/m², wind speed and gusts m/s (always requested as such),
        wind direction degrees, temperature °C, cloud cover %.

        Irradiance values (GHI, DNI, DHI) are averages over the preceding `step_minutes`
        interval, not instantaneous. Missing variables for a model (e.g. DNI on UKMO) are
        represented as NaN (never 0) and emit a UserWarning.
        """
        if resolution not in ("hourly", "minutely_15"):
            raise ValueError(f"Unsupported resolution: {resolution!r}")

        validated_models = self._validate_models(models)

        if not points:
            return pd.DataFrame(columns=list(OUTPUT_COLUMNS))

        fresh_run_times: dict[str, pd.Timestamp | None] | None = None

        def get_fresh_run_times() -> dict[str, pd.Timestamp | None]:
            nonlocal fresh_run_times
            if fresh_run_times is None:
                fresh_run_times = self._fetch_model_run_times(validated_models)
            return fresh_run_times

        # Split N points across at most `max_requests` batches to stay within
        # fair-use limits and avoid overly long query strings.
        batch_size = max(60, math.ceil(len(points) / self.max_requests))
        batches = [points[i : i + batch_size] for i in range(0, len(points), batch_size)]

        frames: list[pd.DataFrame] = []
        empty_models: set[str] = set()
        partial_missing: dict[str, list[str]] = {}
        pending_pacing_delay = 0.0

        for batch in batches:
            df_batch, fetched_from_network, batch_empty, batch_partial = self._fetch_batch(
                batch=batch,
                models=validated_models,
                get_run_times=get_fresh_run_times,
                resolution=resolution,
                forecast_days=forecast_days,
                use_cache=use_cache,
                pacing_delay_before_fetch=pending_pacing_delay,
            )
            frames.append(df_batch)
            empty_models.update(batch_empty)
            for model_name, missing_vars in batch_partial.items():
                if model_name not in partial_missing:
                    partial_missing[model_name] = missing_vars

            if fetched_from_network and self.max_weight_per_minute is not None:
                weight = self._estimate_batch_weight(
                    n_points=len(batch),
                    n_models=len(validated_models),
                    forecast_days=forecast_days,
                    resolution=resolution,
                )
                pending_pacing_delay = 60.0 * (weight / self.max_weight_per_minute)

        for model_name in validated_models:
            if model_name in empty_models:
                warnings.warn(
                    f"Model {model_name!r} returned no weather data; rows contain NaN values.",
                    UserWarning,
                    stacklevel=2,
                )
            elif model_name in partial_missing:
                missing_str = ", ".join(partial_missing[model_name])
                warnings.warn(
                    f"Model {model_name!r} is missing variable(s): {missing_str}; filled with NaN.",
                    UserWarning,
                    stacklevel=2,
                )

        return pd.concat(frames, ignore_index=True)

    def fetch_forecast_with_quantiles(
        self,
        points: Sequence[RoutePoint],
        *,
        headings: Mapping[str, float] | None = None,
        models: Sequence[str] = DEFAULT_MODELS,
        ensemble_models: Sequence[str] = DEFAULT_ENSEMBLE_MODELS,
        resolution: Resolution = "hourly",
        forecast_days: int = 7,
        min_members: int = 10,
        key_aliases: Mapping[str, str] | None = None,
        use_cache: bool = True,
    ) -> pd.DataFrame:
        """The deterministic forecast table with P10/P50/P90 columns next to its values.

        `fetch_forecast` plus `fetch_ensemble_quantiles`, joined by `attach_quantiles`: same rows as
        `fetch_forecast`, plus `ensemble_model`, `ensemble_issue_time_utc` and the quantile columns
        (NaN where a model has no ensemble). With `resolution="minutely_15"` only the full hours get
        quantiles, since ensembles are hourly.
        """
        forecast = self.fetch_forecast(
            points, models=models, resolution=resolution, forecast_days=forecast_days, use_cache=use_cache
        )
        quantiles = self.fetch_ensemble_quantiles(
            points,
            models=ensemble_models,
            headings=headings,
            forecast_days=forecast_days,
            min_members=min_members,
            key_aliases=key_aliases,
            use_cache=use_cache,
        )
        return attach_quantiles(forecast, quantiles)

    def fetch_ensemble_quantiles(
        self,
        points: Sequence[RoutePoint],
        *,
        models: Sequence[str] = DEFAULT_ENSEMBLE_MODELS,
        headings: Mapping[str, float] | None = None,
        forecast_days: int = 7,
        min_members: int = 10,
        key_aliases: Mapping[str, str] | None = None,
        use_cache: bool = True,
    ) -> pd.DataFrame:
        """Fetch ensemble members and reduce them to P10/P50/P90 per point, time and ensemble.

        One row per `(point_id, time_utc, model)`, columns in `ensemble.OUTPUT_COLUMNS`; this table is
        stored apart from `fetch_forecast`'s and joins on `(point_id, time_utc)`. Quantiles use linear
        interpolation over the members with a value; they are NaN where fewer than `min_members` have one.

        GHI (W/m², mean of the preceding hour) and wind speed (m/s) get quantiles directly. Headwind
        (m/s, + against the car) is computed per member from speed, direction and `headings`
        (`str(point_id)` -> travel direction in degrees, see `point_headings`) and then reduced;
        without a heading for a point its headwind columns are NaN. Pessimistic side: P10 for GHI,
        P90 for headwind. Missing variables or models are NaN (never 0) and emit a UserWarning.

        Requests are sized by estimated weight (`max_weight_per_minute`), not by `max_requests`: an
        ensemble call weighs much more than a deterministic one.
        """
        validated_models = self._validate_models(models)
        if not points:
            return pd.DataFrame(columns=list(ENSEMBLE_OUTPUT_COLUMNS))

        per_point = estimate_ensemble_weight(
            n_points=1,
            n_models=len(validated_models),
            n_variables=len(ENSEMBLE_VARIABLES),
            forecast_days=forecast_days,
        )
        if self.max_weight_per_minute is None:
            batch_size = 100
        else:
            batch_size = max(1, min(100, math.floor(self.max_weight_per_minute / per_point)))
        batches = [points[i : i + batch_size] for i in range(0, len(points), batch_size)]

        frames: list[pd.DataFrame] = []
        missing_by_model: dict[str, list[str]] = {}
        pending_pacing_delay = 0.0

        for batch in batches:
            df_batch, fetched_from_network, batch_missing = self._fetch_ensemble_batch(
                batch=batch,
                models=validated_models,
                headings=headings or {},
                forecast_days=forecast_days,
                min_members=min_members,
                key_aliases=key_aliases,
                use_cache=use_cache,
                pacing_delay_before_fetch=pending_pacing_delay,
            )
            frames.append(df_batch)
            for model_name, missing_vars in batch_missing.items():
                missing_by_model.setdefault(model_name, missing_vars)

            if fetched_from_network and self.max_weight_per_minute is not None:
                weight = per_point * len(batch)
                pending_pacing_delay = 60.0 * (weight / self.max_weight_per_minute)

        for model_name, missing_vars in missing_by_model.items():
            missing_str = ", ".join(missing_vars)
            warnings.warn(
                f"Ensemble {model_name!r} is missing variable(s): {missing_str}; filled with NaN.",
                UserWarning,
                stacklevel=2,
            )
        return pd.concat(frames, ignore_index=True)

    def _fetch_ensemble_batch(
        self,
        *,
        batch: Sequence[RoutePoint],
        models: Sequence[str],
        headings: Mapping[str, float],
        forecast_days: int,
        min_members: int,
        key_aliases: Mapping[str, str] | None,
        use_cache: bool,
        pacing_delay_before_fetch: float,
    ) -> tuple[pd.DataFrame, bool, dict[str, list[str]]]:
        params = {
            "latitude": ",".join(f"{p.lat:.5f}" for p in batch),
            "longitude": ",".join(f"{p.lon:.5f}" for p in batch),
            "hourly": ",".join(ENSEMBLE_VARIABLES),
            "models": ",".join(models),
            "forecast_days": str(forecast_days),
            "timezone": "UTC",
            "wind_speed_unit": "ms",
        }
        request = self._client.build_request("GET", self.ensemble_base_url, params=params)
        request_url = str(request.url)

        # Ensemble metadata domains are not mapped, so no model run time is stored (None for all).
        payload, issue_time_utc, _, fetched_from_network = self._get_or_fetch_payload(
            request=request,
            request_url=request_url,
            models=models,
            get_run_times=lambda: {m: None for m in models},
            use_cache=use_cache,
            pacing_delay_before_fetch=pacing_delay_before_fetch,
        )

        items = payload if isinstance(payload, list) else [payload]
        if len(items) != len(batch):
            raise ValueError(f"Expected {len(batch)} location results from Open-Meteo, got {len(items)}")

        frames: list[pd.DataFrame] = []
        missing_by_model: dict[str, list[str]] = {}
        for point, item in zip(batch, items, strict=True):
            if "hourly" not in item:
                raise KeyError(f"'hourly' missing from ensemble response for point {point.point_id!r}")
            block: dict[str, Any] = item["hourly"]
            times = pd.DatetimeIndex(pd.to_datetime(block["time"], utc=True).as_unit("s"))
            n_steps = len(times)

            grouped = split_member_columns(block, ENSEMBLE_VARIABLES)
            suffixes = {suffix for per_var in grouped.values() for suffix in per_var}
            mapping = resolve_model_suffixes(suffixes, models, key_aliases) if suffixes else {}

            for model_name in models:
                members: dict[str, dict[int, Any]] = {var: {} for var in ENSEMBLE_VARIABLES}
                for var in ENSEMBLE_VARIABLES:
                    for suffix, series_by_member in grouped[var].items():
                        if mapping.get(suffix) == model_name:
                            members[var].update(series_by_member)

                wind_ids = sorted(set(members["wind_speed_10m"]) | set(members["wind_direction_10m"]))
                ghi = members_matrix(members["shortwave_radiation"], n_steps)
                ghi = np.where(ghi < 0.0, 0.0, ghi)  # negative irradiance is no light; NaN stays NaN
                speed = members_matrix(members["wind_speed_10m"], n_steps, wind_ids)
                direction = members_matrix(members["wind_direction_10m"], n_steps, wind_ids)

                for var, arr in (
                    ("shortwave_radiation", ghi),
                    ("wind_speed_10m", speed),
                    ("wind_direction_10m", direction),
                ):
                    if arr.size == 0 or np.isnan(arr).all():
                        missing_by_model.setdefault(model_name, []).append(var)

                heading = headings.get(str(point.point_id))
                frames.append(
                    quantile_frame(
                        point_id=str(point.point_id),
                        times=times,
                        model=model_name,
                        ghi=ghi,
                        speed=speed,
                        direction=direction,
                        heading_deg=None if heading is None else float(heading),
                        min_members=min_members,
                        issue_time_utc=issue_time_utc,
                        request_url=request_url,
                    )
                )
        return pd.concat(frames, ignore_index=True), fetched_from_network, missing_by_model

    @staticmethod
    def _validate_models(models: Sequence[str]) -> list[str]:
        if isinstance(models, str):
            raise TypeError("`models` must be a sequence of model names, not a string")

        deduped = list(dict.fromkeys(models))
        if not deduped:
            raise ValueError("At least one weather model must be specified")

        for model_name in deduped:
            if model_name in RETIRED_MODELS:
                retired_date = RETIRED_MODELS[model_name]
                raise ValueError(
                    f"Model {model_name!r} was retired on {retired_date} and no longer produces forecasts."
                )
        return deduped

    @staticmethod
    def _estimate_batch_weight(
        *,
        n_points: int,
        n_models: int,
        forecast_days: int,
        resolution: Resolution,
    ) -> float:
        var_factor = max(1.0, len(WEATHER_VARIABLES) / 10.0)
        day_factor = forecast_days / 7.0
        res_factor = 4.0 if resolution == "minutely_15" else 1.0
        return n_points * n_models * day_factor * var_factor * res_factor

    def _fetch_model_run_times(self, models: Sequence[str]) -> dict[str, pd.Timestamp | None]:
        """Fetch each model's latest run initialization timestamp from Open-Meteo metadata."""
        run_times: dict[str, pd.Timestamp | None] = {}
        for model_name in models:
            if model_name == "best_match":
                run_times[model_name] = None
                continue

            domain = MODEL_METADATA_DOMAINS.get(model_name, model_name)
            meta_url = f"{self.metadata_base_url}/{domain}/static/meta.json"
            request = self._client.build_request("GET", meta_url)
            try:
                response = self._send_with_retry(request)
                payload = response.json()
                init_epoch = int(payload["last_run_initialisation_time"])
                run_times[model_name] = pd.Timestamp(init_epoch, unit="s", tz="UTC").as_unit("s")
            except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                warnings.warn(
                    f"Could not fetch run metadata for model {model_name!r}: {exc}",
                    UserWarning,
                    stacklevel=5,
                )
                run_times[model_name] = None
        return run_times

    def _fetch_batch(
        self,
        *,
        batch: Sequence[RoutePoint],
        models: Sequence[str],
        get_run_times: Callable[[], dict[str, pd.Timestamp | None]],
        resolution: Resolution,
        forecast_days: int,
        use_cache: bool,
        pacing_delay_before_fetch: float,
    ) -> tuple[pd.DataFrame, bool, set[str], dict[str, list[str]]]:
        params = {
            "latitude": ",".join(f"{p.lat:.5f}" for p in batch),
            "longitude": ",".join(f"{p.lon:.5f}" for p in batch),
            resolution: ",".join(WEATHER_VARIABLES),
            "models": ",".join(models),
            "forecast_days": str(forecast_days),
            "timezone": "UTC",
            "wind_speed_unit": "ms",
        }
        request = self._client.build_request("GET", self.base_url, params=params)
        request_url = str(request.url)

        payload, issue_time_utc, model_run_times, fetched_from_network = self._get_or_fetch_payload(
            request=request,
            request_url=request_url,
            models=models,
            get_run_times=get_run_times,
            use_cache=use_cache,
            pacing_delay_before_fetch=pacing_delay_before_fetch,
        )
        df_batch, empty_models, partial_missing = self._parse_batch_payload(
            batch=batch,
            payload=payload,
            models=models,
            model_run_times=model_run_times,
            resolution=resolution,
            issue_time_utc=issue_time_utc,
            request_url=request_url,
        )
        return df_batch, fetched_from_network, empty_models, partial_missing

    def _get_or_fetch_payload(
        self,
        *,
        request: httpx.Request,
        request_url: str,
        models: Sequence[str],
        get_run_times: Callable[[], dict[str, pd.Timestamp | None]],
        use_cache: bool,
        pacing_delay_before_fetch: float = 0.0,
    ) -> tuple[Any, pd.Timestamp, dict[str, pd.Timestamp | None], bool]:
        cache_file = self._cache_path(request_url)
        now_utc = pd.Timestamp(self._now()).tz_convert("UTC").floor("s").as_unit("s")

        if use_cache and cache_file is not None:
            cached = self._read_cache(cache_file, now_utc, models)
            if cached is not None:
                return cached[0], cached[1], cached[2], False

        if pacing_delay_before_fetch > 0:
            self._sleep(pacing_delay_before_fetch)

        response = self._send_with_retry(request)
        payload = response.json()
        model_run_times = get_run_times()

        if cache_file is not None:
            self._write_cache(cache_file, request_url, payload, now_utc, model_run_times)
        return payload, now_utc, model_run_times, True

    def _read_cache(
        self,
        cache_file: Path,
        now_utc: pd.Timestamp,
        models: Sequence[str],
    ) -> tuple[Any, pd.Timestamp, dict[str, pd.Timestamp | None]] | None:
        """Return (payload, issue_time, model_run_times) if valid and fresh, else None."""
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            cached_time = pd.Timestamp(cached["issue_time_utc"]).tz_convert("UTC").as_unit("s")
            payload = cached["payload"]
            raw_run_times = cached["model_run_times"]
            if not isinstance(raw_run_times, dict):
                return None
            model_run_times: dict[str, pd.Timestamp | None] = {}
            for model_name in models:
                val = raw_run_times[model_name]
                model_run_times[model_name] = (
                    None if val is None else pd.Timestamp(val).tz_convert("UTC").as_unit("s")
                )
        except (OSError, ValueError, KeyError, TypeError):
            return None

        age_seconds = (now_utc - cached_time).total_seconds()
        if self.cache_ttl_seconds is None or age_seconds <= self.cache_ttl_seconds:
            return payload, cached_time, model_run_times
        return None

    @staticmethod
    def _write_cache(
        cache_file: Path,
        request_url: str,
        payload: Any,
        issue_time_utc: pd.Timestamp,
        model_run_times: dict[str, pd.Timestamp | None],
    ) -> None:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = cache_file.with_suffix(".json.tmp")
        tmp_file.write_text(
            json.dumps(
                {
                    "issue_time_utc": issue_time_utc.isoformat(),
                    "request_url": request_url,
                    "model_run_times": {
                        model_name: (None if ts is None else ts.isoformat())
                        for model_name, ts in model_run_times.items()
                    },
                    "payload": payload,
                }
            ),
            encoding="utf-8",
        )
        tmp_file.replace(cache_file)

    def _send_with_retry(self, request: httpx.Request) -> httpx.Response:
        """Send an HTTP request with exponential back-off on 429/5xx and transport errors."""
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            try:
                response = self._client.send(request)
                if response.status_code not in RETRYABLE_STATUS_CODES:
                    response.raise_for_status()
                    return response

                if attempt == self.max_retries:
                    response.raise_for_status()

                self._sleep(self._retry_delay(response, attempt))
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt == self.max_retries:
                    raise
                delay = min(self.max_retry_delay_seconds, self.backoff_base_seconds * (2**attempt))
                self._sleep(delay)

        raise RuntimeError("Retry loop exited unexpectedly") from last_exc

    def _retry_delay(self, response: httpx.Response, attempt: int) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after is not None:
            try:
                return min(self.max_retry_delay_seconds, max(0.0, float(retry_after)))
            except ValueError:
                pass
        return min(self.max_retry_delay_seconds, self.backoff_base_seconds * (2**attempt))

    def _parse_batch_payload(
        self,
        *,
        batch: Sequence[RoutePoint],
        payload: Any,
        models: Sequence[str],
        model_run_times: dict[str, pd.Timestamp | None],
        resolution: Resolution,
        issue_time_utc: pd.Timestamp,
        request_url: str,
    ) -> tuple[pd.DataFrame, set[str], dict[str, list[str]]]:
        # Open-Meteo returns a single JSON object for 1 coordinate and a list for >= 2.
        items = payload if isinstance(payload, list) else [payload]
        if len(items) != len(batch):
            raise ValueError(f"Expected {len(batch)} location results from Open-Meteo, got {len(items)}")

        step_minutes = 15 if resolution == "minutely_15" else 60
        single_model = len(models) == 1
        frames: list[pd.DataFrame] = []
        empty_models: set[str] = set()
        partial_missing: dict[str, list[str]] = {}

        for point, item in zip(batch, items, strict=True):
            if resolution not in item:
                raise KeyError(
                    f"Resolution {resolution!r} missing from response for point {point.point_id!r}"
                )

            block: dict[str, Any] = item[resolution]
            time_series = pd.to_datetime(block["time"], utc=True).as_unit("s")
            n_steps = len(time_series)

            for model_name in models:
                data: dict[str, Any] = {
                    "point_id": str(point.point_id),
                    "time_utc": time_series,
                    "step_minutes": step_minutes,
                }
                missing_vars: list[str] = []

                for var in WEATHER_VARIABLES:
                    suffixed_key = f"{var}_{model_name}"
                    if suffixed_key in block:
                        raw_values = block[suffixed_key]
                    elif single_model and var in block:
                        raw_values = block[var]
                    else:
                        raw_values = None

                    if raw_values is None:
                        series = pd.Series(np.nan, index=range(n_steps), dtype="float64")
                    else:
                        series = pd.to_numeric(pd.Series(raw_values), errors="coerce").astype("float64")
                    if var in IRRADIANCE_VARIABLES:
                        series = series.clip(lower=0.0)  # models give e.g. -1 W/m² at night

                    if series.isna().all():
                        missing_vars.append(var)
                    data[var] = series.to_numpy()

                if len(missing_vars) == len(WEATHER_VARIABLES):
                    empty_models.add(model_name)
                elif missing_vars and model_name not in partial_missing:
                    partial_missing[model_name] = missing_vars

                run_ts = model_run_times.get(model_name)
                run_col = (
                    pd.Series(run_ts, index=range(n_steps), dtype="datetime64[s, UTC]")
                    if run_ts is not None
                    else pd.Series(pd.NaT, index=range(n_steps), dtype="datetime64[s, UTC]")
                )

                data["model"] = model_name
                data["model_run_utc"] = run_col
                data["issue_time_utc"] = issue_time_utc
                data["request_url"] = request_url
                frames.append(pd.DataFrame(data)[list(OUTPUT_COLUMNS)])

        return pd.concat(frames, ignore_index=True), empty_models, partial_missing

    def _cache_path(self, request_url: str) -> Path | None:
        if self.cache_dir is None:
            return None
        digest = hashlib.sha256(request_url.encode("utf-8")).hexdigest()[:16]
        return self.cache_dir / f"{digest}.json"
