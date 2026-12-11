# Bridge between the backend's planner and the MOD modules
# The API plans with the speed optimiser in its arrival-time loop and gets its SoC
# band from the risk check. Those read a segments table, race rules and an `interpolate`
# weather; the backend stores the route (route_segments), the forecast (weather_forecasts) and the
# race config. This turns one into the other, and the optimiser's plan back into the series the API
# answers with.
#
# In:
#   route_segments(route, rules, start_km): the route cut at every km point and at each control stop
#       and clock border ahead (so the optimiser stops exactly there), from where the car is;
#   race_rules_for(config, route): the race config's rules with the route's own stops and finish;
#   forecast_table(rows): stored forecast rows as a forecast table for `interpolate`, the latest
#       issue winning;
#   band_forecasts(forecast, headings): the P50 day (the forecast), and the P10 and P90 days
#       (the risk check's quantile forecast; 80 % / 110 % of the forecast when it has no ensemble
#       at all, as the backend assumed before);
#   band_weathers(rows, route, segments, shift_h): the three days as weather for the optimiser, with
#       ClearSky where there is no forecast, FillWithClearSky where it does not reach (its time
#       range) and ShiftedClouds for clouds earlier or later than forecast (what-ifs).
# Out:
#   plan_series, race_days, moving_kmh: the plan per km point, its race days and its cruise speed.
#
# The database writes 0 for a value it does not have: a band of zeros is no band, and DNI / DHI of 0
# under a sunny GHI are not given (the energy model then splits the GHI itself, Erbs). The headwind
# quantiles are not stored yet, so the band from a stored forecast is the sun's only.

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from solar_race_planner.ingest.interpolate import SegmentWeather
from solar_race_planner.model.optimiser import Plan
from solar_race_planner.model.race_rules import RaceRules
from solar_race_planner.model.risk import quantile_forecast
from solar_race_planner.model.wind import DEFAULT_Z0_M

BANDS = ("p10", "p50", "p90")
ASSUMED_BAND = {"p10": 0.8, "p90": 1.1}  # no ensemble at all: these shares of the forecast's sun
CLEAR_SKY_BAND = {"p10": 0.8, "p50": 0.95, "p90": 1.0}  # no forecast: these shares of a clear sky
CALM = {"temperature_2m": 25.0, "wind_speed_10m": 0.0, "wind_direction_10m": 0.0}  # with a clear sky
EDGE_MERGE_KM = 0.001  # a stop or border this close to a km point replaces it: no 1 m segments
SHIFT_MAX_SHARE = 1.2  # moved clouds give at most this share of the clear sky
SHIFT_DARK_W_M2 = 50.0  # a clear sky below this has no share to carry: the clear sky itself
RACE_CLOCK = "Australia/Darwin"  # race days are counted on this clock (the backend's TIMEZONE)
IRRADIANCE_SPLIT = ("direct_normal_irradiance", "diffuse_radiation")

ClearSkyCurve = Callable[[np.ndarray, np.ndarray, pd.DatetimeIndex], np.ndarray]


def clear_sky_w_m2(lat, lon, times) -> np.ndarray:
    # Clear-sky GHI, W/m^2: 1050 sin(elevation)^1.2, the sun from a simple declination and hour
    # angle. The backend's curve (planner.clear_sky_ghi, the web app's sample data), many at once.
    t = _utc_index(times)
    hours = t.hour + t.minute / 60
    declination = -np.radians(23.44) * np.cos(2 * np.pi / 365 * (t.day_of_year + hours / 24 + 10))
    hour_angle = np.radians(15 * (hours + t.second / 3600 + np.asarray(lon, dtype=float) / 15 - 12))
    lat_r = np.radians(np.asarray(lat, dtype=float))
    sin_h = np.sin(lat_r) * np.sin(declination) + np.cos(lat_r) * np.cos(declination) * np.cos(hour_angle)
    return np.where(sin_h > 0, 1050.0 * np.clip(sin_h, 0.0, None) ** 1.2, 0.0)


# ---------------------------------------------------------------- the route and the rules


def route_segments(route, rules: RaceRules, start_km: float = 0.0) -> pd.DataFrame:
    # The optimiser's segments from where the car is to the finish. route: the backend's Route
    # (points every km with their road, end_km). A control stop or clock border ahead becomes an edge
    # (it replaces a km point closer than EDGE_MERGE_KM); each segment has the road of the point it
    # starts after.
    end = float(route.end_km)

    def ahead(km: float) -> bool:
        return start_km + EDGE_MERGE_KM < km < end - EDGE_MERGE_KM

    fixed = [
        km for km in [*(s.km for s in rules.stops), *(z.until_km for z in rules.zones[:-1])] if ahead(km)
    ]
    grid = [p.km for p in route.points if ahead(p.km) and all(abs(p.km - f) >= EDGE_MERGE_KM for f in fixed)]
    edges = np.array(sorted({float(start_km), end, *map(float, grid), *map(float, fixed)}))

    point_km = np.array([p.km for p in route.points], dtype=float)
    road = [route.points[i] for i in np.maximum(np.searchsorted(point_km, edges[:-1], side="right") - 1, 0)]
    return pd.DataFrame(
        {
            "segment_id": np.arange(len(edges) - 1),
            "km_start": edges[:-1],
            "km_end": edges[1:],
            "lat": [p.lat for p in road],
            "lon": [p.lon for p in road],
            "heading_deg": [p.heading_deg for p in road],
            "speed_limit_kmh": [p.speed_limit_kmh for p in road],
            "grade": [p.grade for p in road],
            "z0_m": [getattr(p, "z0_m", DEFAULT_Z0_M) for p in road],
        }
    )


def race_rules_for(config: dict, route) -> RaceRules:
    # The race rules from the race config, with the route's own control stops (on its km, once each,
    # between the start and the end) and its end as the finish: the km the segments are on
    stops, seen = [], set()
    for name, km in sorted(route.stops, key=lambda stop: stop[1]):
        if name not in seen and 0 < km < route.end_km:
            seen.add(name)
            stops.append({"name": name, "km": float(km)})
    return RaceRules.from_config({**config, "control_stops": stops}, finish_km=float(route.end_km))


# ---------------------------------------------------------------- the forecast


def forecast_table(rows: Sequence) -> tuple[pd.DataFrame, pd.DataFrame]:
    # Stored forecast rows (anything with the weather_forecasts columns) as a forecast table for
    # `interpolate` and its points table. One point per km; for the same km and time the latest issue
    # wins. The step is the most common gap between times.
    latest: dict[tuple[float, datetime], object] = {}
    for f in rows:
        key = (round(float(f.km), 3), _utc(f.valid_time))
        if key not in latest or _utc(f.issued_at) > _utc(latest[key].issued_at):
            latest[key] = f
    if not latest:
        raise ValueError("no forecast rows")
    keys = sorted(latest)

    def column(name: str, missing: float = 0.0) -> np.ndarray:
        values = (getattr(latest[k], name, None) for k in keys)
        return np.array([missing if v is None else float(v) for v in values])

    km = np.array([k[0] for k in keys])
    times = pd.DatetimeIndex([k[1] for k in keys])
    ends = times.unique().sort_values()
    gaps = pd.Series(ends[1:] - ends[:-1])
    step_min = int(gaps.mode().iloc[0].total_seconds() // 60) if len(gaps) else 60
    ghi, dni, dhi = column("ghi_w_m2"), column("dni_w_m2"), column("dhi_w_m2")
    p10, p50, p90 = column("ghi_p10"), column("ghi_p50"), column("ghi_p90")
    band = (p10 > 0) | (p50 > 0) | (p90 > 0)  # all zeros: no band

    point_id = np.array([f"{k:.3f}" for k in km])
    forecast = pd.DataFrame(
        {
            "point_id": point_id,
            "time_utc": times,
            "step_minutes": step_min,
            "shortwave_radiation": ghi,
            "temperature_2m": column("temp_c", 25.0),
            "wind_speed_10m": column("wind_speed_ms"),
            "wind_direction_10m": column("wind_dir_deg"),
            "ghi_p10": np.where(band, p10, np.nan),
            "ghi_p90": np.where(band, p90, np.nan),
            "headwind_p10": np.nan,  # not stored yet
            "headwind_p90": np.nan,
        }
    )
    if np.all((dni + dhi)[ghi > 0] > 0):  # given wherever there is sun
        forecast["direct_normal_irradiance"], forecast["diffuse_radiation"] = dni, dhi
    points = pd.DataFrame({"point_id": point_id, "km": km}).drop_duplicates("point_id", ignore_index=True)
    return forecast, points


def band_forecasts(
    forecast: pd.DataFrame, headings: Mapping[str, float]
) -> tuple[dict[str, pd.DataFrame], bool]:
    # The P10, P50 and P90 days as forecast tables, and whether the band was assumed (no ensemble).
    # headings: travel direction per point_id, which the risk check's headwind quantiles are measured along.
    if forecast.reindex(columns=["ghi_p10", "ghi_p90"]).isna().all(axis=None):
        return {"p10": _sun_times(forecast, ASSUMED_BAND["p10"]), "p50": forecast,
                "p90": _sun_times(forecast, ASSUMED_BAND["p90"])}, True  # fmt: skip
    days = {side: quantile_forecast(forecast, headings, side) for side in ("p10", "p90")}
    return {**days, "p50": forecast}, False


def band_weathers(rows: Sequence, route, segments: pd.DataFrame, shift_h: float = 0.0) -> tuple[dict, bool]:
    # The P10, P50 and P90 weather for the optimiser and the check, and whether the band was assumed.
    # No forecast rows: a clear sky (CLEAR_SKY_BAND shares of it). Else the stored forecast,
    # a clear sky where it does not reach, and the clouds moved by shift_h hours.
    if not rows:
        return {b: ClearSky(segments, CLEAR_SKY_BAND[b]) for b in BANDS}, False
    forecast, points = forecast_table(rows)
    route_km = np.array([p.km for p in route.points], dtype=float)
    nearest = np.maximum(np.searchsorted(route_km, points.km.to_numpy(), side="right") - 1, 0)
    headings = dict(zip(points.point_id, (route.points[i].heading_deg for i in nearest), strict=True))
    days, assumed = band_forecasts(forecast, headings)
    weathers = {}
    for b in BANDS:
        weather = FillWithClearSky(SegmentWeather(days[b], points, segments), segments, CLEAR_SKY_BAND[b])
        weathers[b] = ShiftedClouds(weather, segments, shift_h) if shift_h else weather
    return weathers, assumed


def _sun_times(forecast: pd.DataFrame, share: float) -> pd.DataFrame:
    # The forecast with `share` of its sun (GHI, and DNI / DHI where given)
    out = forecast.assign(shortwave_radiation=forecast.shortwave_radiation * share)
    for c in IRRADIANCE_SPLIT:
        if c in out:
            out[c] = out[c] * share
    return out


# ---------------------------------------------------------------- weather without (enough) forecast


class ClearSky:
    # A clear sky times `factor` (the band's share of it), calm and 25 °C: the weather where there is
    # no forecast. Every row is `extrapolated`: nothing here is forecast.
    def __init__(self, segments: pd.DataFrame, factor: float, clear_sky: ClearSkyCurve = clear_sky_w_m2):
        self.where = segments.set_index("segment_id")[["lat", "lon"]]
        self.factor, self.clear_sky = factor, clear_sky

    def interpolate(self, segment_ids, arrival_times) -> pd.DataFrame:
        ids, times = np.asarray(segment_ids), _utc_index(arrival_times)
        place = self.where.loc[ids]
        n = len(ids)
        return pd.DataFrame(
            {
                "segment_id": ids,
                "time_utc": times,
                "shortwave_radiation": self.factor
                * self.clear_sky(place.lat.to_numpy(), place.lon.to_numpy(), times),
                **{name: np.full(n, value) for name, value in CALM.items()},
                "extrapolated": np.ones(n, dtype=bool),
            }
        )

    def clear_sky_share(self, segment_ids, arrival_times) -> float:
        return 1.0


class FillWithClearSky:
    # The forecast, and a clear sky as above where it does not reach: the rows `interpolate` marks
    # `extrapolated` (before its first or after its last time), which it would otherwise hold.
    def __init__(
        self, weather, segments: pd.DataFrame, factor: float, clear_sky: ClearSkyCurve = clear_sky_w_m2
    ):
        self.weather, self.clear = weather, ClearSky(segments, factor, clear_sky)

    def interpolate(self, segment_ids, arrival_times) -> pd.DataFrame:
        rows = self.weather.interpolate(segment_ids, arrival_times)
        out = rows.extrapolated.to_numpy(dtype=bool)
        if not out.any():
            return rows
        clear = self.clear.interpolate(segment_ids, arrival_times)
        rows = rows.copy()
        for name in ["shortwave_radiation", *CALM]:
            rows[name] = np.where(out, clear[name].to_numpy(), rows[name].to_numpy(dtype=float))
        for name in IRRADIANCE_SPLIT:
            if name in rows:
                rows[name] = np.where(out, np.nan, rows[name].to_numpy(dtype=float))
        return rows

    def clear_sky_share(self, segment_ids, arrival_times) -> float:
        return float(self.weather.interpolate(segment_ids, arrival_times).extrapolated.mean())


class ShiftedClouds:
    # Clouds `shift_h` hours later (+) or earlier (-) than forecast: at time t the car meets the
    # forecast for t - shift_h, but under the sun of t. The clouds keep their share of the clear sky
    # (at most SHIFT_MAX_SHARE; none to carry when the clear sky then was dark); DNI and DHI scale
    # with the GHI (all diffuse where it was 0). Wind and air are the forecast's for t - shift_h.
    def __init__(
        self, weather, segments: pd.DataFrame, shift_h: float, clear_sky: ClearSkyCurve = clear_sky_w_m2
    ):
        self.weather, self.shift = weather, pd.Timedelta(hours=shift_h)
        self.where = segments.set_index("segment_id")[["lat", "lon"]]
        self.clear_sky = clear_sky

    def interpolate(self, segment_ids, arrival_times) -> pd.DataFrame:
        ids, now = np.asarray(segment_ids), _utc_index(arrival_times)
        then = now - self.shift
        rows = self.weather.interpolate(ids, then).copy()
        place = self.where.loc[ids]
        lat, lon = place.lat.to_numpy(), place.lon.to_numpy()
        clear_now, clear_then = self.clear_sky(lat, lon, now), self.clear_sky(lat, lon, then)

        ghi = rows.shortwave_radiation.to_numpy(dtype=float)
        light = clear_then > SHIFT_DARK_W_M2
        share = np.where(light, np.clip(ghi / np.where(light, clear_then, 1.0), 0.0, SHIFT_MAX_SHARE), 1.0)
        moved = share * clear_now
        if set(IRRADIANCE_SPLIT) <= set(rows.columns):
            sun = ghi > 0
            scale = np.where(sun, moved / np.where(sun, ghi, 1.0), 0.0)
            rows["direct_normal_irradiance"] = rows.direct_normal_irradiance.to_numpy(dtype=float) * scale
            rows["diffuse_radiation"] = np.where(
                sun, rows.diffuse_radiation.to_numpy(dtype=float) * scale, moved
            )
        rows["shortwave_radiation"] = moved
        rows["time_utc"] = now
        return rows

    def clear_sky_share(self, segment_ids, arrival_times) -> float:
        return self.weather.clear_sky_share(segment_ids, _utc_index(arrival_times) - self.shift)


# ---------------------------------------------------------------- the plan, as the API answers


def plan_series(
    plan: Plan,
    start_time: datetime,
    start_soc: float,
    socs: Mapping[str, np.ndarray],
    array_w: np.ndarray,
    motor_w: np.ndarray,
) -> dict:
    # One value per km point: point 0 is where and when the car starts, with its SoC; point i is the
    # end of segment i - 1, its arrival time and the SoC there (socs: per band, one per segment).
    # Speed and power are those of the segment that starts at the point; the finish keeps the last
    # speed, with no power.
    seg = plan.segments
    return {
        "km": [float(seg.km_start.iloc[0]), *seg.km_end.astype(float)],
        "time_utc": [start_time, *pd.DatetimeIndex(seg.arrival_utc).to_pydatetime()],
        "speed_kmh": [*seg.speed_kmh.astype(float), float(seg.speed_kmh.iloc[-1])],
        "soc": {band: [float(start_soc), *np.asarray(values, dtype=float)] for band, values in socs.items()},
        "solar_power_w": [*np.asarray(array_w, dtype=float), 0.0],
        "motor_power_w": [*np.asarray(motor_w, dtype=float), 0.0],
    }


def race_days(
    plan: Plan, start_km: float, clock: str = RACE_CLOCK, race_start: datetime | None = None
) -> list[dict]:
    # Race days: each night on the way ends one. Numbered by local date from the day the race set off
    # (`race_start`, for a re-plan from the road; else the day this plan sets off);
    # a night where it starts (before the window opens) comes before it moves. A control stop the
    # window closes during is one stop until the morning, so any stop that ends on a later local date
    # than it starts is a night.
    zone = ZoneInfo(clock)
    seg = plan.segments
    first_h = float(seg.km_end.iloc[0] - seg.km_start.iloc[0]) / float(seg.speed_kmh.iloc[0])
    set_off = (pd.Timestamp(seg.arrival_utc.iloc[0]) - pd.Timedelta(hours=first_h)).tz_convert(zone).date()
    first_day = set_off
    if race_start is not None:
        set_off = min(set_off, pd.Timestamp(race_start).tz_convert(zone).date())
    end_km = float(seg.km_end.iloc[-1])
    stops = plan.stops
    start_day = pd.DatetimeIndex(stops.start_utc).tz_convert(zone).normalize()
    end_day = pd.DatetimeIndex(stops.end_utc).tz_convert(zone).normalize()
    overnight = (stops.kind == "night").to_numpy() | (end_day > start_day)
    ahead = ((stops.km > start_km + 1e-9) & (stops.km < end_km - 1e-9)).to_numpy()
    nights = stops[overnight & ahead]

    days, day, day_start = [], (first_day - set_off).days + 1, float(start_km)
    for night in nights.itertuples():
        days.append({"day": day, "start_km": round(day_start, 3), "end_km": round(float(night.km), 3)})
        day = (pd.Timestamp(night.end_utc).tz_convert(zone).date() - set_off).days + 1
        day_start = float(night.km)
    days.append({"day": day, "start_km": round(day_start, 3), "end_km": round(end_km, 3)})
    return days


def moving_kmh(plan: Plan) -> float:
    # The average speed while moving: the distance over the driving time (stops and nights left out)
    seg = plan.segments
    length = (seg.km_end - seg.km_start).to_numpy(dtype=float)
    return float(length.sum() / (length / seg.speed_kmh.to_numpy(dtype=float)).sum())


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _utc_index(times) -> pd.DatetimeIndex:
    index = pd.DatetimeIndex(times)
    return index.tz_localize(UTC) if index.tz is None else index.tz_convert(UTC)
