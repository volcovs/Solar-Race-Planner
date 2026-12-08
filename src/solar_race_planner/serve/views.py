"""What the web app reads: the route as GeoJSON, the latest plan and the forecast along it (SCRUM-39).

Shapes are in docs/data-contracts.md and frontend/src/lib/{plan,route}.ts. Everything here is
built from the database through storage.access and returned as plain JSON-safe dicts; the
router caches the serialised result.
"""

import bisect
import math
from collections.abc import Sequence
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from solar_race_planner.model.planner import (
    TIMEZONE,
    RaceRules,
    RoutePoint,
    Weather,
    nominal_route,
    route_from_segments,
)
from solar_race_planner.storage import access

ATTRIBUTION = "© OpenStreetMap contributors, ODbL"
MAP_BIN_KM = 1.0  # the map's route is aggregated to bins this long
SIMPLIFY_TOLERANCE_DEG = 0.0005  # ~50 m: invisible at route zoom, removes most straight-road points
COORD_DECIMALS = 5  # ~1 m
MAX_DETAIL_SPAN_KM = 200.0  # full-resolution segments are served for a window at most this long


# --------------------------------------------------------------------------------------------------
# Route


def route_geojson(segments: Sequence, rules: RaceRules) -> dict:
    """The map's route: a simplified line, the stops, and one feature per km with its attributes.

    The `route` line and the stop points are the file the map already reads (RouteFile in
    frontend/src/lib/route.ts); `segment` features carry the road attributes per MAP_BIN_KM.
    """
    bins = _bins(segments, MAP_BIN_KM)
    line = [_lonlat(s) for s in segments]
    length_km = _length_km(segments)
    features = [
        _feature({"kind": "route", "length_km": round(length_km, 3)}, "LineString", simplify(line)),
        *(_feature(props, "Point", coords) for props, coords in _stop_points(segments, rules, length_km)),
    ]
    for i, group in enumerate(bins):
        # Each bin's line runs from its first point to the next bin's first, so bins join up.
        end = bins[i + 1][0] if i + 1 < len(bins) else group[-1]
        coords = [_lonlat(s) for s in group] + ([_lonlat(end)] if end is not group[-1] else [])
        features.append(_feature(_bin_attributes(group, end), "LineString", simplify(coords)))
    return {
        "type": "FeatureCollection",
        "attribution": ATTRIBUTION,
        "bin_km": MAP_BIN_KM,
        "features": features,
    }


def route_segments_geojson(segments: Sequence) -> dict:
    """Every stored 100 m segment in a km window, as points with all their attributes."""
    return {
        "type": "FeatureCollection",
        "attribution": ATTRIBUTION,
        "features": [
            _feature(
                {
                    "kind": "segment",
                    "segment_index": s.segment_index,
                    "km": round(s.km, 3),
                    "elevation_m": round(s.elevation_m, 1),
                    "slope_pct": round(s.slope_pct, 2),
                    "heading_deg": round(s.heading_deg, 1),
                    "speed_limit_kmh": s.speed_limit_kmh,
                    "roughness_z0": s.roughness_z0,
                    "is_control_stop": s.is_control_stop,
                    "control_stop_name": s.control_stop_name,
                },
                "Point",
                _lonlat(s),
            )
            for s in segments
        ],
    }


def _bins(segments: Sequence, bin_km: float) -> list[list]:
    bins: dict[int, list] = {}
    for s in segments:
        bins.setdefault(int(s.km // bin_km), []).append(s)
    return [bins[k] for k in sorted(bins)]


def _bin_attributes(group: list, end) -> dict:
    east = sum(math.sin(math.radians(s.heading_deg)) for s in group)
    north = sum(math.cos(math.radians(s.heading_deg)) for s in group)
    stop = next((s for s in group if s.is_control_stop), None)
    return {
        "kind": "segment",
        "km_start": round(group[0].km, 3),
        "km_end": round(end.km if end is not group[-1] else group[-1].km, 3),
        "elevation_m": round(sum(s.elevation_m for s in group) / len(group), 1),
        "slope_pct": round(sum(s.slope_pct for s in group) / len(group), 2),
        "heading_deg": round(math.degrees(math.atan2(east, north)) % 360.0, 1),
        "speed_limit_kmh": min(s.speed_limit_kmh for s in group),  # the lowest, like the planner
        "roughness_z0": round(max(s.roughness_z0 for s in group), 4),
        "control_stop_name": (stop.control_stop_name or "Control stop") if stop else None,
    }


def _stop_points(segments: Sequence, rules: RaceRules, length_km: float) -> list[tuple[dict, list]]:
    first, last = segments[0], segments[-1]
    stops = [({"kind": "start", "name": rules.start_name, "km": 0.0}, _lonlat(first))]
    for s in segments:
        if s.is_control_stop:
            name = s.control_stop_name or "Control stop"
            stops.append(({"kind": "control_stop", "name": name, "km": round(s.km, 3)}, _lonlat(s)))
    stops.append(({"kind": "finish", "name": rules.finish_name, "km": round(length_km, 3)}, _lonlat(last)))
    return stops


def _length_km(segments: Sequence) -> float:
    spacing = segments[-1].km - segments[-2].km if len(segments) > 1 else 0.0
    return segments[-1].km + max(spacing, 0.0)


def _lonlat(s) -> list[float]:
    return [round(s.longitude, COORD_DECIMALS), round(s.latitude, COORD_DECIMALS)]


def _feature(properties: dict, geometry_type: str, coordinates: list) -> dict:
    return {
        "type": "Feature",
        "properties": properties,
        "geometry": {"type": geometry_type, "coordinates": coordinates},
    }


def simplify(points: list[list[float]], tolerance: float = SIMPLIFY_TOLERANCE_DEG) -> list[list[float]]:
    """Douglas-Peucker: drop points closer than `tolerance` (degrees) to the line through their
    neighbours. Iterative, so a 30,000-point route doesn't hit the recursion limit."""
    if len(points) < 3:
        return list(points)
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        a, b = stack.pop()
        far, far_d = -1, tolerance
        for i in range(a + 1, b):
            d = _off_line(points[i], points[a], points[b])
            if d > far_d:
                far, far_d = i, d
        if far >= 0:
            keep[far] = True
            stack += [(a, far), (far, b)]
    return [p for p, k in zip(points, keep, strict=True) if k]


def _off_line(p: list[float], a: list[float], b: list[float]) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    if dx == 0 and dy == 0:
        return math.hypot(p[0] - a[0], p[1] - a[1])
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy)))
    return math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy))


# --------------------------------------------------------------------------------------------------
# Plan


def latest_plan_response(session: Session, plan_id: str, min_soc: float) -> dict | None:
    """The latest plan in the web app's shape (PlanResponse): what its job stored, or rebuilt from
    `plans` / `plan_segments` for a plan that no job made. `min_soc` is used only when rebuilding,
    where the car profile isn't stored."""
    stored = access.get_plan_job_result(session, plan_id)
    if stored:
        return stored
    plan = access.get_plan(session, plan_id)
    rows = access.get_plan_segments(session, plan_id)
    if plan is None or not rows:
        return None
    rules = RaceRules.from_yaml()
    times = [_as_utc(r.arrival_time) for r in rows]
    kms = [r.km for r in rows]
    route_stops = [
        {"kind": "control_stop", "name": name, "km": km}
        for name, km, _, _ in rules.control_stops
        if kms[0] < km < kms[-1]
    ]
    return {
        "plan_id": plan.id,
        "created_at": _iso(_as_utc(plan.created_at)),
        "timezone": TIMEZONE,
        "min_soc": min_soc,
        "stops": [
            {"kind": "start", "name": rules.start_name if kms[0] <= 0.05 else "Re-plan point", "km": kms[0]},
            *route_stops,
            {"kind": "finish", "name": rules.finish_name, "km": kms[-1]},
        ],
        "days": _days(kms, times),
        "km": [round(k, 3) for k in kms],
        "time_utc": [_iso(t) for t in times],
        "speed_kmh": [round(r.target_speed_kmh, 2) for r in rows],
        "soc": [round(r.soc_p50, 4) for r in rows],
        "soc_p10": [round(r.soc_p10, 4) for r in rows],
        "soc_p90": [round(r.soc_p90, 4) for r in rows],
        "safe_under_p10": plan.safe_under_p10,
        "total_time_hours": plan.total_time_hours,
        "provenance": plan.provenance or {},
    }


def _days(kms: list[float], times: list[datetime]) -> list[dict]:
    """Race days from the local date of each planned time: a day runs to the last km reached on it."""
    zone = ZoneInfo(TIMEZONE)
    days: list[dict] = []
    current = None
    for km, t in zip(kms, times, strict=True):
        date = t.astimezone(zone).date()
        if date != current:
            current = date
            days.append({"day": len(days) + 1, "start_km": km, "end_km": km})
        days[-1]["end_km"] = km
    return days


# --------------------------------------------------------------------------------------------------
# Forecast


def forecast_response(segments: Sequence, forecasts: Sequence, plan: dict, issued_at: datetime) -> dict:
    """The latest forecast issue at each plan sample's km and planned time (ForecastResponse).

    Irradiance is the P50 band and headwind is the wind along the road (+ against the car), both as
    the planner reads them (model.planner.Weather), so this is what a plan made now would assume.
    Where the issue doesn't reach a km or time, that is clear sky and calm, as in the planner;
    `clear_sky_share` says how much of the route that is.
    """
    rules = RaceRules.from_yaml()
    route = route_from_segments(segments, rules) if len(segments) >= 2 else nominal_route(rules)
    point_km = [p.km for p in route.points]
    weather = Weather(forecasts)
    ghi, headwind = [], []
    for km, time_utc in zip(plan["km"], plan["time_utc"], strict=True):
        road = route.points[max(bisect.bisect_right(point_km, km) - 1, 0)]
        point = RoutePoint(km, road.lat, road.lon, road.grade, road.heading_deg, road.speed_limit_kmh)
        sample = weather.at(point, datetime.fromisoformat(time_utc).timestamp())
        ghi.append(round(sample.ghi["p50"], 1))
        headwind.append(round(sample.headwind_ms, 2))
    sources = sorted({f.source for f in forecasts if f.source})
    return {
        "model": ", ".join(sources) or "clear sky",
        "issue_time_utc": _iso(issued_at),
        "plan_id": plan["plan_id"],
        "km": plan["km"],
        "time_utc": plan["time_utc"],
        "ghi_w_m2": ghi,
        "headwind_ms": headwind,
        "clear_sky_share": round(weather.clear_sky_samples / weather.samples, 3) if weather.samples else 1.0,
    }


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _iso(dt: datetime) -> str:
    return _as_utc(dt).isoformat().replace("+00:00", "Z")
