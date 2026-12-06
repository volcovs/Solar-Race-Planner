"""Weather on each segment at the time the car gets there (WX-06), for the energy model.

The forecast exists only at the forecast points (every ~15 km, WX-02) and on its time steps (hourly).
`SegmentWeather` reads the tables once; `interpolate(segment_ids, arrival_times)` then answers in a
few NumPy operations, as the optimiser calls it many times.

- Time: linear between forecast steps. Irradiance (`shortwave_radiation`, `direct_normal_irradiance`,
  `diffuse_radiation`) is a mean, and `wind_gusts_10m` a maximum, over the preceding step (as Open-Meteo
  gives them), so each of those values, and their quantiles, sits at the middle of its step; the other
  variables are instantaneous and sit on the step's time.
- Space: between the two forecast points either side of the segment's middle, weighted by inverse
  distance along the route (the nearer point counts more; linear in km).
- Wind direction is averaged as a direction (unit vectors), so 350° and 10° give 0°, not 180°.
- Before the first or after the last forecast step, and before the first or after the last point,
  the nearest value is held; `extrapolated` marks the rows held in time.
- A value missing at either neighbour (a variable the model does not give) stays NaN.

The result keeps the forecast's column names (`shortwave_radiation`, `temperature_2m`, ...), which
the energy model reads (model/model.py, model/wind.py). One weather model at a time: pick it with
`model` when the forecast holds several.
"""

from collections.abc import Sequence

import numpy as np
import pandas as pd

# Not values to interpolate.
META_COLUMNS = {
    "point_id", "time_utc", "step_minutes", "model", "model_run_utc", "issue_time_utc", "request_url", "km",
}  # fmt: skip
# Values over the preceding step (Open-Meteo: irradiance means, gusts the maximum), not at its end.
OVER_STEP = ("shortwave_radiation", "direct_normal_irradiance", "diffuse_radiation", "wind_gusts_10m")
DIRECTION_PREFIX = "wind_direction"


class SegmentWeather:
    """The forecast laid out for fast lookups along the route.

    `forecast`: rows as in `data/forecasts/forecast.parquet` (or the historical files);
    `points`: `point_id` and `km`, as in `data/route/forecast_points.parquet`;
    `segments`: `segment_id`, `km_start`, `km_end`, as in `data/route/segments.parquet`.
    """

    def __init__(
        self, forecast: pd.DataFrame, points: pd.DataFrame, segments: pd.DataFrame, model: str | None = None
    ) -> None:
        forecast = _one_model(forecast, model)
        forecast = forecast.assign(time_utc=pd.to_datetime(forecast.time_utc, utc=True).dt.as_unit("ns"))
        steps = forecast.step_minutes.unique()
        if len(steps) != 1:
            raise ValueError(f"forecast mixes step lengths {sorted(steps)}")
        step = pd.Timedelta(minutes=int(steps[0]))

        point_km = points.set_index(points.point_id.astype(str)).km
        used = sorted(set(forecast.point_id.astype(str)), key=lambda p: point_km[p])
        missing = set(forecast.point_id.astype(str)) - set(point_km.index)
        if missing:
            raise ValueError(f"forecast points not in the points table: {sorted(missing)[:5]}")
        self.point_km = point_km[used].to_numpy(dtype=float)
        if np.any(np.diff(self.point_km) <= 0):
            raise ValueError("two forecast points share a km")

        self.times = np.unique(_ns(forecast.time_utc))  # step ends
        self.variables = [
            c
            for c in forecast.columns
            if c not in META_COLUMNS and pd.api.types.is_numeric_dtype(forecast[c])
        ]
        grid = forecast.assign(point_id=forecast.point_id.astype(str)).pivot_table(
            index="point_id", columns="time_utc", values=self.variables, aggfunc="first", dropna=False
        )
        # One (points × times) array per variable, NaN where a point has no value for a time.
        full = pd.MultiIndex.from_product([self.variables, pd.to_datetime(self.times, utc=True)])
        grid = grid.reindex(index=used, columns=full)
        self.values = {v: grid[v].to_numpy(dtype=float) for v in self.variables}
        self.step_ns = int(step.value)

        mid = (segments.km_start.to_numpy(dtype=float) + segments.km_end.to_numpy(dtype=float)) / 2
        self.segment_km = pd.Series(mid, index=segments.segment_id.to_numpy())

    def interpolate(self, segment_ids: Sequence[int], arrival_times) -> pd.DataFrame:
        """Conditions on each segment at its arrival time: one row per (segment, time) pair given.

        `arrival_times` are UTC (naive times are taken as UTC). Columns: `segment_id`, `time_utc`,
        `km` (the segment's middle), every forecast variable, and `extrapolated` (the time lies
        outside the forecast's first..last step, so the nearest step was held).
        """
        ids = np.asarray(segment_ids)
        times = _ns(pd.Series(pd.to_datetime(arrival_times, utc=True)))
        if len(ids) != len(times):
            raise ValueError(f"{len(ids)} segments but {len(times)} arrival times")
        km = self.segment_km.reindex(ids).to_numpy()
        if np.isnan(km).any():
            raise ValueError(f"unknown segment ids: {ids[np.isnan(km)][:5].tolist()}")

        left, right, w_km = _brackets(self.point_km, km)
        out = {"segment_id": ids, "time_utc": pd.to_datetime(times, utc=True), "km": km}
        cache: dict[bool, tuple] = {}
        for var in self.variables:
            mean = var.startswith(OVER_STEP)
            if mean not in cache:  # step ends for instantaneous values, step middles for means
                axis = self.times - self.step_ns // 2 if mean else self.times
                cache[mean] = _brackets(axis.astype(float), times.astype(float))
            before, after, w_t = cache[mean]
            grid = self.values[var]
            if var.startswith(DIRECTION_PREFIX):
                rad = np.radians(grid)
                east = _blend(np.sin(rad), left, right, w_km, before, after, w_t)
                north = _blend(np.cos(rad), left, right, w_km, before, after, w_t)
                out[var] = np.degrees(np.arctan2(east, north)) % 360
            else:
                out[var] = _blend(grid, left, right, w_km, before, after, w_t)
        out["extrapolated"] = (times < self.times[0]) | (times > self.times[-1])
        return pd.DataFrame(out)


def interpolate(
    forecast: pd.DataFrame,
    points: pd.DataFrame,
    segments: pd.DataFrame,
    segment_ids: Sequence[int],
    arrival_times,
    model: str | None = None,
) -> pd.DataFrame:
    """One-off `SegmentWeather(...).interpolate(...)`; build `SegmentWeather` once to call it often."""
    return SegmentWeather(forecast, points, segments, model).interpolate(segment_ids, arrival_times)


def _one_model(forecast: pd.DataFrame, model: str | None) -> pd.DataFrame:
    if "model" not in forecast:
        return forecast
    if model is not None:
        chosen = forecast[forecast.model == model]
        if chosen.empty:
            raise ValueError(f"no forecast from model {model!r}; it has {sorted(forecast.model.unique())}")
        return chosen
    if forecast.model.nunique() > 1:
        raise ValueError(f"forecast holds models {sorted(forecast.model.unique())}: pick one with `model`")
    return forecast


def _brackets(axis: np.ndarray, x: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """For each x: the indices either side on a sorted axis and the weight of the right one.
    Outside the axis both are the end and the weight is 0: the end value is held."""
    right = np.clip(np.searchsorted(axis, x, side="right"), 1, len(axis) - 1) if len(axis) > 1 else None
    if right is None:
        zeros = np.zeros(len(x), dtype=int)
        return zeros, zeros, np.zeros(len(x))
    left = right - 1
    weight = np.clip((x - axis[left]) / (axis[right] - axis[left]), 0.0, 1.0)
    return left, right, weight


def _blend(grid, left, right, w_km, before, after, w_t) -> np.ndarray:
    """Bilinear: linear in time at the two points, then inverse-distance (linear) in km between them."""
    at_left = grid[left, before] * (1 - w_t) + grid[left, after] * w_t
    at_right = grid[right, before] * (1 - w_t) + grid[right, after] * w_t
    return at_left * (1 - w_km) + at_right * w_km


def _ns(times: pd.Series) -> np.ndarray:
    return pd.to_datetime(times, utc=True).to_numpy(dtype="datetime64[ns]").astype("int64")
