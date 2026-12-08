"""Shared day-by-day plan export service for CSV and printable PDF outputs."""

from __future__ import annotations

import csv
import io
import os
import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from fpdf import FPDF
from sqlalchemy import select
from sqlalchemy.orm import Session

from solar_race_planner.storage import access
from solar_race_planner.storage.models import Plan, PlanSegment, RouteSegment

_DEFAULT_TIMEZONE = "Australia/Darwin"
_DEFAULT_STOP_MINUTES = 30
_DEFAULT_START_NAME = "Start"
_DEFAULT_START_KM = 0.0
_DEFAULT_FINISH_NAME = "Finish"
_DEFAULT_FINISH_KM = 3026.92
_STOP_MATCH_TOLERANCE_KM = 2.0
_LOW_SOC_P50_PCT = 20.0
_LOW_SOC_P10_PCT = 15.0

CSV_COLUMNS: tuple[str, ...] = (
    "day",
    "date_local",
    "time_local",
    "time_utc",
    "timezone",
    "segment_index",
    "km_start",
    "km_end",
    "stage_name",
    "is_control_stop",
    "control_stop_name",
    "control_stop_hold_min",
    "target_speed_kmh",
    "soc_pct",
    "soc_p10_pct",
    "soc_p90_pct",
    "solar_power_w",
    "motor_power_w",
    "plan_id",
    "forecast_issued_utc",
    "car_profile_hash",
    "git_sha",
)


class PlanNotFoundError(LookupError):
    """Raised when a requested plan does not exist in storage."""

    def __init__(self, plan_id: str) -> None:
        self.plan_id = plan_id
        super().__init__(f"Plan '{plan_id}' not found")


@dataclass(frozen=True)
class ControlStopConfig:
    """Configured race control stop."""

    name: str
    km: float


@dataclass(frozen=True)
class RaceExportConfig:
    """Race timezone and route metadata used for plan exports."""

    timezone: str = _DEFAULT_TIMEZONE
    control_stop_minutes: int = _DEFAULT_STOP_MINUTES
    control_stops: tuple[ControlStopConfig, ...] = ()
    start_name: str = _DEFAULT_START_NAME
    start_km: float = _DEFAULT_START_KM
    finish_name: str = _DEFAULT_FINISH_NAME
    finish_km: float = _DEFAULT_FINISH_KM


@dataclass(frozen=True)
class ExportProvenance:
    """Traceability metadata included in CSV columns and PDF footers."""

    plan_id: str
    created_at_utc: str
    forecast_issued_utc: str | None
    car_profile_hash: str
    git_sha: str
    model_name: str | None
    dataset_id: str | None
    safe_under_p10: bool


@dataclass(frozen=True)
class ControlStopETA:
    """Control-stop arrival, departure, and SoC checkpoint for a race day."""

    name: str
    km: float
    eta_local: str
    etd_local: str
    eta_utc: str
    hold_duration_min: int
    soc_p50_pct: float
    soc_p10_pct: float
    is_low_soc: bool


@dataclass(frozen=True)
class StageRow:
    """Single stage/segment row in local race time."""

    day: int
    date_local: str
    time_local: str
    time_utc: str
    tz_name: str
    tz_abbr: str
    segment_index: int
    km_start: float
    km_end: float
    stage_name: str
    is_control_stop: bool
    control_stop_name: str | None
    control_stop_hold_min: int | None
    target_speed_kmh: float
    soc_p50_pct: float
    soc_p10_pct: float
    soc_p90_pct: float
    solar_power_w: float
    motor_power_w: float
    is_low_soc: bool
    control_stop_etd_local: str | None = None


@dataclass(frozen=True)
class DaySummary:
    """Summary metrics for a single race day."""

    day_number: int
    date_local: str
    tz_name: str
    tz_abbr: str
    start_km: float
    end_km: float
    distance_km: float
    start_soc_pct: float
    end_soc_pct: float
    min_soc_p10_pct: float
    avg_speed_kmh: float
    overnight_stop_time_local: str
    overnight_stop_km: float
    overnight_stop_location: str
    is_finish_day: bool
    has_low_soc: bool


@dataclass(frozen=True)
class DayPlan:
    """All exportable information for a single race day."""

    summary: DaySummary
    control_stops: tuple[ControlStopETA, ...]
    stages: tuple[StageRow, ...]


@dataclass(frozen=True)
class PlanExportBundle:
    """Day-grouped race plan ready for CSV or PDF rendering."""

    provenance: ExportProvenance
    timezone_name: str
    days: tuple[DayPlan, ...]
    all_rows: tuple[StageRow, ...]


def _resolve_race_config_path(config_path: Path | None = None) -> Path | None:
    if config_path is not None:
        return config_path if config_path.exists() else None
    env_path = os.environ.get("SRP_RACE_CONFIG", "").strip()
    candidates = [
        *([] if not env_path else [Path(env_path)]),
        Path("configs/race.bwsc.yaml"),
        Path(__file__).resolve().parents[4] / "configs" / "race.bwsc.yaml",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def load_race_export_config(config_path: Path | None = None) -> RaceExportConfig:
    """Load local race timezone and control-stop metadata from the race config YAML."""
    resolved = _resolve_race_config_path(config_path)
    if resolved is None:
        return RaceExportConfig()

    raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    clock_entries = raw.get("clock") or []
    first_clock_tz = (
        clock_entries[0].get("timezone") if isinstance(clock_entries, list) and clock_entries else None
    )
    tz_name = (
        raw.get("timezone")
        or (raw.get("reference_race") or {}).get("timezone")
        or first_clock_tz
        or _DEFAULT_TIMEZONE
    )
    # Validate IANA timezone early; fall back to Australia/Darwin if misconfigured.
    try:
        ZoneInfo(str(tz_name))
    except Exception:
        tz_name = _DEFAULT_TIMEZONE

    stops = tuple(
        ControlStopConfig(name=str(s["name"]), km=float(s["km"]))
        for s in (raw.get("control_stops") or [])
        if "name" in s and "km" in s
    )
    route_cfg = raw.get("route") or {}
    start_cfg = route_cfg.get("start") or {}
    finish_cfg = route_cfg.get("finish") or {}

    return RaceExportConfig(
        timezone=str(tz_name),
        control_stop_minutes=int(raw.get("control_stop_minutes", _DEFAULT_STOP_MINUTES)),
        control_stops=stops,
        start_name=str(start_cfg.get("name", _DEFAULT_START_NAME)),
        start_km=float(start_cfg.get("km", _DEFAULT_START_KM)),
        finish_name=str(finish_cfg.get("name", _DEFAULT_FINISH_NAME)),
        finish_km=float(finish_cfg.get("km", _DEFAULT_FINISH_KM)),
    )


def _as_utc(dt: datetime) -> datetime:
    """Normalize a datetime to timezone-aware UTC (SQLite strips tzinfo on read)."""
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _format_iso_utc(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _as_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return _as_utc(parsed).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return text


def _extract_provenance(plan: Plan) -> ExportProvenance:
    prov = plan.provenance if isinstance(plan.provenance, dict) else {}

    forecast_raw = None
    for key in (
        "weather_issued_at",
        "weather_issue",
        "forecast_issued_at",
        "forecast_issue_time",
        "issue_time_utc",
    ):
        if prov.get(key) is not None:
            forecast_raw = prov[key]
            break

    git_sha = "N/A"
    for key in ("git_sha", "git_commit", "code_version"):
        val = prov.get(key)
        if val is not None and str(val).strip():
            git_sha = str(val).strip()
            break

    model_name = str(prov["model_name"]).strip() if prov.get("model_name") else None
    dataset_id = str(prov["dataset_id"]).strip() if prov.get("dataset_id") else None

    return ExportProvenance(
        plan_id=plan.id,
        created_at_utc=_as_utc(plan.created_at).strftime("%Y-%m-%dT%H:%M:%SZ"),
        forecast_issued_utc=_format_iso_utc(forecast_raw),
        car_profile_hash=plan.car_profile_hash,
        git_sha=git_sha,
        model_name=model_name,
        dataset_id=dataset_id,
        safe_under_p10=bool(plan.safe_under_p10),
    )


def _match_control_stops(
    session: Session,
    segments: list[PlanSegment],
    cfg: RaceExportConfig,
) -> dict[int, tuple[str, int]]:
    """Map segment_index -> (control_stop_name, hold_minutes) using DB route stops then config."""
    matched: dict[int, tuple[str, int]] = {}
    matched_names: set[str] = set()

    if not segments:
        return matched

    seg_indices = {s.segment_index for s in segments}
    db_stops = (
        session.execute(
            select(RouteSegment).where(
                RouteSegment.is_control_stop.is_(True),
                RouteSegment.segment_index.in_(seg_indices),
            )
        )
        .scalars()
        .all()
    )
    for route_seg in db_stops:
        if route_seg.control_stop_name:
            matched[route_seg.segment_index] = (route_seg.control_stop_name, cfg.control_stop_minutes)
            matched_names.add(route_seg.control_stop_name)

    for stop in cfg.control_stops:
        if stop.name in matched_names:
            continue
        candidates = [
            seg
            for seg in segments
            if seg.segment_index not in matched and abs(seg.km - stop.km) <= _STOP_MATCH_TOLERANCE_KM
        ]
        if candidates:
            best = min(candidates, key=lambda s: (abs(s.km - stop.km), s.segment_index))
            matched[best.segment_index] = (stop.name, cfg.control_stop_minutes)
            matched_names.add(stop.name)

    return matched


def _build_stage_name(
    km: float,
    stop_name: str | None,
    landmarks: list[tuple[float, str]],
    cfg: RaceExportConfig,
) -> str:
    if stop_name is not None:
        return f"Control Stop: {stop_name}"
    if abs(km - cfg.start_km) <= 0.5:
        return cfg.start_name
    if abs(km - cfg.finish_km) <= _STOP_MATCH_TOLERANCE_KM:
        return cfg.finish_name

    landmark_kms = [lm[0] for lm in landmarks]
    idx = bisect_right(landmark_kms, km)
    prev_name = landmarks[idx - 1][1] if idx > 0 else cfg.start_name
    next_name = landmarks[idx][1] if idx < len(landmarks) else cfg.finish_name
    if prev_name == next_name:
        return prev_name
    return f"{prev_name} -> {next_name}"


def _build_landmarks(cfg: RaceExportConfig) -> list[tuple[float, str]]:
    landmarks = [(cfg.start_km, cfg.start_name)]
    landmarks.extend((stop.km, stop.name) for stop in cfg.control_stops)
    landmarks.append((cfg.finish_km, cfg.finish_name))
    landmarks.sort(key=lambda item: item[0])
    return landmarks


def build_plan_export(
    session: Session,
    plan_id: str,
    config_path: Path | None = None,
) -> PlanExportBundle:
    """Fetch a plan and build its timezone-converted, day-by-day export bundle."""
    plan = access.get_latest_plan(session) if plan_id == "latest" else access.get_plan(session, plan_id)
    if plan is None:
        raise PlanNotFoundError(plan_id)

    cfg = load_race_export_config(config_path)
    tz = ZoneInfo(cfg.timezone)
    provenance = _extract_provenance(plan)

    sorted_segments = sorted(plan.segments, key=lambda s: (s.segment_index, s.km))
    if not sorted_segments:
        start_utc = _as_utc(plan.start_time)
        start_local = start_utc.astimezone(tz)
        tz_abbr = start_local.tzname() or cfg.timezone
        start_soc_pct = round(plan.start_soc * 100.0, 1)
        summary = DaySummary(
            day_number=1,
            date_local=start_local.date().isoformat(),
            tz_name=cfg.timezone,
            tz_abbr=tz_abbr,
            start_km=plan.start_km,
            end_km=plan.start_km,
            distance_km=0.0,
            start_soc_pct=start_soc_pct,
            end_soc_pct=start_soc_pct,
            min_soc_p10_pct=start_soc_pct,
            avg_speed_kmh=0.0,
            overnight_stop_time_local=start_local.strftime(f"%H:%M {tz_abbr}"),
            overnight_stop_km=plan.start_km,
            overnight_stop_location=f"km {plan.start_km:.1f}",
            is_finish_day=False,
            has_low_soc=start_soc_pct <= _LOW_SOC_P50_PCT,
        )
        return PlanExportBundle(
            provenance=provenance,
            timezone_name=cfg.timezone,
            days=(DayPlan(summary=summary, control_stops=(), stages=()),),
            all_rows=(),
        )

    stop_map = _match_control_stops(session, sorted_segments, cfg)
    landmarks = _build_landmarks(cfg)

    grouped_by_date: dict[date, list[tuple[PlanSegment, datetime, datetime]]] = defaultdict(list)
    for seg in sorted_segments:
        utc_dt = _as_utc(seg.arrival_time)
        local_dt = utc_dt.astimezone(tz)
        grouped_by_date[local_dt.date()].append((seg, utc_dt, local_dt))

    ordered_dates = sorted(grouped_by_date.keys())
    total_days = len(ordered_dates)
    days: list[DayPlan] = []
    all_rows: list[StageRow] = []

    for day_number, local_date in enumerate(ordered_dates, start=1):
        day_entries = grouped_by_date[local_date]
        day_stages: list[StageRow] = []
        day_stops: list[ControlStopETA] = []

        for idx, (seg, utc_dt, local_dt) in enumerate(day_entries):
            tz_abbr = local_dt.tzname() or cfg.timezone
            next_km = day_entries[idx + 1][0].km if idx + 1 < len(day_entries) else seg.km
            stop_info = stop_map.get(seg.segment_index)
            stop_name = stop_info[0] if stop_info is not None else None
            stop_hold_min = stop_info[1] if stop_info is not None else None

            soc_p50_pct = seg.soc_p50 * 100.0
            soc_p10_pct = seg.soc_p10 * 100.0
            soc_p90_pct = seg.soc_p90 * 100.0
            is_low_soc = (soc_p50_pct <= _LOW_SOC_P50_PCT) or (soc_p10_pct <= _LOW_SOC_P10_PCT)

            stage_name = _build_stage_name(seg.km, stop_name, landmarks, cfg)
            time_local_str = local_dt.strftime(f"%H:%M:%S {tz_abbr}")
            time_utc_str = utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            etd_local_str = (
                (local_dt + timedelta(minutes=stop_hold_min)).strftime(f"%H:%M {tz_abbr}")
                if stop_name is not None and stop_hold_min is not None
                else None
            )

            row = StageRow(
                day=day_number,
                date_local=local_date.isoformat(),
                time_local=time_local_str,
                time_utc=time_utc_str,
                tz_name=cfg.timezone,
                tz_abbr=tz_abbr,
                segment_index=seg.segment_index,
                km_start=seg.km,
                km_end=next_km,
                stage_name=stage_name,
                is_control_stop=stop_name is not None,
                control_stop_name=stop_name,
                control_stop_hold_min=stop_hold_min,
                target_speed_kmh=seg.target_speed_kmh,
                soc_p50_pct=soc_p50_pct,
                soc_p10_pct=soc_p10_pct,
                soc_p90_pct=soc_p90_pct,
                solar_power_w=seg.solar_power_w,
                motor_power_w=seg.motor_power_w,
                is_low_soc=is_low_soc,
                control_stop_etd_local=etd_local_str,
            )
            day_stages.append(row)
            all_rows.append(row)

            if stop_name is not None and stop_hold_min is not None and etd_local_str is not None:
                day_stops.append(
                    ControlStopETA(
                        name=stop_name,
                        km=seg.km,
                        eta_local=local_dt.strftime(f"%H:%M {tz_abbr}"),
                        etd_local=etd_local_str,
                        eta_utc=time_utc_str,
                        hold_duration_min=stop_hold_min,
                        soc_p50_pct=soc_p50_pct,
                        soc_p10_pct=soc_p10_pct,
                        is_low_soc=is_low_soc,
                    )
                )

        first_row = day_stages[0]
        last_row = day_stages[-1]
        last_local_dt = day_entries[-1][2]
        last_tz_abbr = last_local_dt.tzname() or cfg.timezone
        start_km = first_row.km_start
        end_km = last_row.km_end
        weighted_legs = [
            (r.km_end - r.km_start, r.target_speed_kmh)
            for r in day_stages
            if r.km_end > r.km_start and r.target_speed_kmh > 0
        ]
        if weighted_legs:
            total_leg_km = sum(dist for dist, _ in weighted_legs)
            avg_speed = sum(dist * spd for dist, spd in weighted_legs) / total_leg_km
        else:
            positive_speeds = [r.target_speed_kmh for r in day_stages if r.target_speed_kmh > 0]
            avg_speed = sum(positive_speeds) / len(positive_speeds) if positive_speeds else 0.0
        is_finish_day = day_number == total_days and abs(end_km - cfg.finish_km) <= _STOP_MATCH_TOLERANCE_KM

        if last_row.is_control_stop and last_row.control_stop_name:
            stop_location = last_row.control_stop_name
        elif is_finish_day:
            stop_location = cfg.finish_name
        else:
            stop_location = f"km {end_km:.1f}"

        summary = DaySummary(
            day_number=day_number,
            date_local=local_date.isoformat(),
            tz_name=cfg.timezone,
            tz_abbr=last_tz_abbr,
            start_km=start_km,
            end_km=end_km,
            distance_km=max(0.0, end_km - start_km),
            start_soc_pct=first_row.soc_p50_pct,
            end_soc_pct=last_row.soc_p50_pct,
            min_soc_p10_pct=min(r.soc_p10_pct for r in day_stages),
            avg_speed_kmh=avg_speed,
            overnight_stop_time_local=last_local_dt.strftime(f"%H:%M {last_tz_abbr}"),
            overnight_stop_km=end_km,
            overnight_stop_location=stop_location,
            is_finish_day=is_finish_day,
            has_low_soc=any(r.is_low_soc for r in day_stages),
        )
        days.append(
            DayPlan(
                summary=summary,
                control_stops=tuple(day_stops),
                stages=tuple(day_stages),
            )
        )

    return PlanExportBundle(
        provenance=provenance,
        timezone_name=cfg.timezone,
        days=tuple(days),
        all_rows=tuple(all_rows),
    )


def render_plan_csv(bundle: PlanExportBundle) -> str:
    """Render a plan export bundle as a clean RFC-4180 CSV string with explicit units."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, lineterminator="\r\n")
    writer.writeheader()

    prov = bundle.provenance
    for row in bundle.all_rows:
        writer.writerow(
            {
                "day": row.day,
                "date_local": row.date_local,
                "time_local": row.time_local,
                "time_utc": row.time_utc,
                "timezone": row.tz_name,
                "segment_index": row.segment_index,
                "km_start": f"{row.km_start:.2f}",
                "km_end": f"{row.km_end:.2f}",
                "stage_name": row.stage_name,
                "is_control_stop": "true" if row.is_control_stop else "false",
                "control_stop_name": row.control_stop_name or "",
                "control_stop_hold_min": (
                    str(row.control_stop_hold_min) if row.control_stop_hold_min is not None else ""
                ),
                "target_speed_kmh": f"{row.target_speed_kmh:.1f}",
                "soc_pct": f"{row.soc_p50_pct:.1f}",
                "soc_p10_pct": f"{row.soc_p10_pct:.1f}",
                "soc_p90_pct": f"{row.soc_p90_pct:.1f}",
                "solar_power_w": f"{row.solar_power_w:.1f}",
                "motor_power_w": f"{row.motor_power_w:.1f}",
                "plan_id": prov.plan_id,
                "forecast_issued_utc": prov.forecast_issued_utc or "",
                "car_profile_hash": prov.car_profile_hash,
                "git_sha": prov.git_sha,
            }
        )
    return buf.getvalue()


def _pdf_safe(text: str) -> str:
    """Ensure text uses Latin-1 characters only so core Helvetica never fails."""
    normalized = (
        text.replace("\u2192", "->")
        .replace("\u2190", "<-")
        .replace("\u2014", "-")
        .replace("\u2013", "-")
        .replace("\u2026", "...")
    )
    return normalized.encode("latin-1", errors="replace").decode("latin-1")


def _fit_text_to_width(pdf: FPDF, text: str, max_width_mm: float) -> str:
    """Truncate text with '...' if its rendered width exceeds max_width_mm."""
    if pdf.get_string_width(text) <= max_width_mm:
        return text
    suffix = "..."
    trimmed = text
    while trimmed and pdf.get_string_width(trimmed + suffix) > max_width_mm:
        trimmed = trimmed[:-1]
    return (trimmed + suffix) if trimmed else suffix


def _short_hash(value: str) -> str:
    return value[:12] if len(value) > 32 else value


def _condense_day_stages(stages: tuple[StageRow, ...], max_rows: int) -> list[StageRow]:
    """Condense dense segment lists to fit cleanly on one printable page while keeping key points."""
    n = len(stages)
    if n <= max_rows or max_rows <= 0:
        return list(stages)

    pinned: set[int] = {0, n - 1}
    for idx, stage in enumerate(stages):
        if stage.is_control_stop:
            pinned.add(idx)

    low_soc_indices = [idx for idx, stage in enumerate(stages) if stage.is_low_soc]
    if low_soc_indices:
        min_idx = min(low_soc_indices, key=lambda idx: stages[idx].soc_p10_pct)
        pinned.add(min_idx)

    if len(pinned) > max_rows:
        # Keep first, last, and control stops up to max_rows.
        selected = sorted(pinned)[: max_rows - 1] + [n - 1]
        selected_indices = sorted(set(selected))
    else:
        selected_set = set(pinned)
        step = (n - 1) / max(1, max_rows - 1)
        pos = 0.0
        while len(selected_set) < max_rows and pos < n:
            candidate = min(n - 1, round(pos))
            selected_set.add(candidate)
            pos += step
        # Fill sequentially if rounding collided on short ranges.
        for idx in range(n):
            if len(selected_set) >= max_rows:
                break
            selected_set.add(idx)
        selected_indices = sorted(selected_set)

    condensed: list[StageRow] = []
    for pos, idx in enumerate(selected_indices):
        row = stages[idx]
        if pos + 1 < len(selected_indices):
            next_row = stages[selected_indices[pos + 1]]
            span_end = next_row.km_start
        else:
            span_end = stages[-1].km_end
        condensed.append(
            StageRow(
                day=row.day,
                date_local=row.date_local,
                time_local=row.time_local,
                time_utc=row.time_utc,
                tz_name=row.tz_name,
                tz_abbr=row.tz_abbr,
                segment_index=row.segment_index,
                km_start=row.km_start,
                km_end=max(row.km_end, span_end),
                stage_name=row.stage_name,
                is_control_stop=row.is_control_stop,
                control_stop_name=row.control_stop_name,
                control_stop_hold_min=row.control_stop_hold_min,
                target_speed_kmh=row.target_speed_kmh,
                soc_p50_pct=row.soc_p50_pct,
                soc_p10_pct=row.soc_p10_pct,
                soc_p90_pct=row.soc_p90_pct,
                solar_power_w=row.solar_power_w,
                motor_power_w=row.motor_power_w,
                is_low_soc=row.is_low_soc,
                control_stop_etd_local=row.control_stop_etd_local,
            )
        )
    return condensed


def _format_forecast_local(forecast_utc: str | None, tz_name: str) -> str:
    if not forecast_utc:
        return "N/A"
    try:
        parsed = datetime.fromisoformat(forecast_utc.replace("Z", "+00:00"))
        local_dt = _as_utc(parsed).astimezone(ZoneInfo(tz_name))
        abbr = local_dt.tzname() or tz_name
        return local_dt.strftime(f"%d %b %H:%M {abbr}")
    except Exception:
        return forecast_utc


def _hhmm(local_time_str: str) -> str:
    return local_time_str.split(" ", 1)[0][:5]


def _corridor_label(stage: StageRow, next_stage: StageRow | None) -> str:
    if not stage.control_stop_name:
        return stage.stage_name
    if next_stage is not None:
        if next_stage.control_stop_name:
            return f"{stage.control_stop_name} -> {next_stage.control_stop_name}"
        if "->" in next_stage.stage_name:
            dest = next_stage.stage_name.split("->", 1)[1].strip()
            return f"{stage.control_stop_name} -> {dest}"
    return f"From {stage.control_stop_name}"


def _render_pdf_day_header(
    pdf: FPDF,
    summary: DaySummary,
    provenance: ExportProvenance,
    total_days: int,
) -> None:
    y_top = 10.0
    parsed_date = date.fromisoformat(summary.date_local)
    date_label = parsed_date.strftime("%a %d %b %Y")

    # Left: Inverted DAY pill + date + P10 safety badge
    pdf.set_xy(8, y_top)
    pdf.set_fill_color(0, 0, 0)
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(26, 8.5, _pdf_safe(f"DAY {summary.day_number} / {total_days}"), border=1, align="C", fill=True)

    pdf.set_xy(36, y_top)
    pdf.set_text_color(0, 0, 0)
    pdf.set_font("Helvetica", "B", 15.5)
    date_text = _fit_text_to_width(pdf, _pdf_safe(f"{date_label} ({summary.tz_abbr})"), 75.0)
    pdf.cell(76, 8.5, date_text, border=0, align="L")

    is_p10_risk = (not provenance.safe_under_p10) or summary.has_low_soc
    badge_x = 113.0
    pdf.set_xy(badge_x, y_top + 1.0)
    pdf.set_draw_color(0, 0, 0)
    pdf.set_line_width(0.45)
    if is_p10_risk:
        pdf.set_fill_color(0, 0, 0)
        pdf.set_text_color(255, 255, 255)
        badge_text = "P10 RISK"
    else:
        pdf.set_fill_color(255, 255, 255)
        pdf.set_text_color(0, 0, 0)
        badge_text = "P10 SAFE"
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.cell(22, 6.5, badge_text, border=1, align="C", fill=True)

    # Right: Prominent stale-printout freshness block (Plan ID + Forecast + km span)
    forecast_local = _format_forecast_local(provenance.forecast_issued_utc, summary.tz_name)
    pdf.set_text_color(0, 0, 0)
    pdf.set_xy(137, y_top - 0.5)
    pdf.set_font("Helvetica", "B", 9)
    pdf.cell(
        65, 4.2, _fit_text_to_width(pdf, _pdf_safe(f"Plan: {_short_hash(provenance.plan_id)}"), 65), align="R"
    )
    pdf.set_xy(137, y_top + 3.8)
    pdf.cell(65, 4.2, _fit_text_to_width(pdf, _pdf_safe(f"Forecast: {forecast_local}"), 65), align="R")
    pdf.set_xy(137, y_top + 8.1)
    pdf.set_font("Helvetica", "", 8.5)
    pdf.cell(
        65,
        4.0,
        _pdf_safe(f"km {summary.start_km:.1f} -> {summary.end_km:.1f}"),
        align="R",
    )

    y_rule = y_top + 13.5
    pdf.set_draw_color(0, 0, 0)
    pdf.set_line_width(0.7)
    pdf.line(8, y_rule, 202, y_rule)
    pdf.set_y(y_rule + 2.0)


def _render_pdf_summary_strip(pdf: FPDF, summary: DaySummary) -> None:
    y_top = pdf.get_y()
    tile_h = 15.0
    stop_verb = "FINISH" if summary.is_finish_day else "OVERNIGHT STOP"
    low_label = (
        f"{summary.min_soc_p10_pct:.0f}% [LOW SoC]"
        if summary.has_low_soc
        else f"{summary.min_soc_p10_pct:.0f}%"
    )

    tiles = (
        (30.0, "DISTANCE", f"{summary.distance_km:.1f} km", False),
        (36.0, "TARGET AVG", f"{summary.avg_speed_kmh:.1f} km/h", False),
        (42.0, "SoC START -> END", f"{summary.start_soc_pct:.0f}% -> {summary.end_soc_pct:.0f}%", False),
        (38.0, "MIN P10 SoC", low_label, summary.has_low_soc),
        (
            48.0,
            stop_verb,
            f"{_hhmm(summary.overnight_stop_time_local)} @ {summary.overnight_stop_location}",
            False,
        ),
    )

    x = 8.0
    pdf.set_draw_color(0, 0, 0)
    pdf.set_line_width(0.35)
    for width, label, value, inverted in tiles:
        if inverted:
            pdf.set_fill_color(0, 0, 0)
            pdf.set_text_color(255, 255, 255)
        else:
            pdf.set_fill_color(242, 242, 242)
            pdf.set_text_color(0, 0, 0)

        pdf.rect(x, y_top, width, tile_h, style="DF")
        pdf.set_xy(x + 1.5, y_top + 1.6)
        pdf.set_font("Helvetica", "B", 7.5)
        pdf.cell(width - 3.0, 3.8, _pdf_safe(label), border=0, align="L")

        pdf.set_xy(x + 1.5, y_top + 6.4)
        font_size = 10.0 if inverted else (11.0 if len(value) > 15 else 12.5)
        pdf.set_font("Helvetica", "B", font_size)
        pdf.cell(
            width - 3.0, 6.2, _fit_text_to_width(pdf, _pdf_safe(value), width - 3.0), border=0, align="L"
        )
        x += width

    pdf.set_text_color(0, 0, 0)
    pdf.set_y(y_top + tile_h + 3.0)


def _render_pdf_soc_profile(pdf: FPDF, day: DayPlan) -> None:
    """Render a compact (~22mm tall) B&W vector SoC envelope strip (P50 solid, P10 dashed, 15% floor)."""
    if len(day.stages) < 2 or day.summary.end_km <= day.summary.start_km:
        return

    y_top = pdf.get_y()
    pdf.set_text_color(0, 0, 0)
    pdf.set_font("Helvetica", "B", 8.5)
    pdf.set_xy(8, y_top)
    pdf.cell(
        194,
        4.0,
        "BATTERY SoC PROFILE (P50 solid · P10 dashed · 15% safety floor dotted)",
        border=0,
        new_x="LMARGIN",
        new_y="NEXT",
    )

    plot_x = 18.0
    plot_y = y_top + 4.5
    plot_w = 184.0
    plot_h = 17.5

    # Y-axis labels in 10 mm gutter
    pdf.set_font("Helvetica", "", 7.0)
    for pct, lbl_y in ((100, plot_y - 1.5), (50, plot_y + plot_h * 0.5 - 1.8), (0, plot_y + plot_h - 2.5)):
        pdf.set_xy(8, lbl_y)
        pdf.cell(9, 3.5, f"{pct}%", align="R")

    # White plot box with crisp black border
    pdf.set_fill_color(255, 255, 255)
    pdf.set_draw_color(0, 0, 0)
    pdf.set_line_width(0.3)
    pdf.rect(plot_x, plot_y, plot_w, plot_h, style="DF")

    def _y_for_soc(soc_pct: float) -> float:
        clamped = max(0.0, min(100.0, soc_pct))
        return plot_y + plot_h * (1.0 - clamped / 100.0)

    km_min = day.summary.start_km
    km_span = max(0.1, day.summary.end_km - km_min)

    def _x_for_km(km: float) -> float:
        frac = max(0.0, min(1.0, (km - km_min) / km_span))
        return plot_x + frac * plot_w

    # Faint 50% midline
    pdf.set_draw_color(200, 200, 200)
    pdf.set_line_width(0.2)
    y_50 = _y_for_soc(50.0)
    pdf.line(plot_x, y_50, plot_x + plot_w, y_50)

    # Dotted 15% safety floor
    pdf.set_draw_color(0, 0, 0)
    pdf.set_line_width(0.25)
    pdf.set_dash_pattern(dash=1.0, gap=1.5)
    y_15 = _y_for_soc(_LOW_SOC_P10_PCT)
    pdf.line(plot_x, y_15, plot_x + plot_w, y_15)
    pdf.set_dash_pattern()

    # Control-stop vertical ticks
    pdf.set_draw_color(140, 140, 140)
    pdf.set_line_width(0.25)
    for stop in day.control_stops:
        sx = _x_for_km(stop.km)
        pdf.line(sx, plot_y, sx, plot_y + plot_h)

    # Downsample to <= 60 points for crisp vector lines even on 200+ segment days
    plot_points = _condense_day_stages(day.stages, max_rows=60)
    p10_coords = [(_x_for_km(s.km_start), _y_for_soc(s.soc_p10_pct)) for s in plot_points]
    p50_coords = [(_x_for_km(s.km_start), _y_for_soc(s.soc_p50_pct)) for s in plot_points]

    # Dashed P10 line
    pdf.set_draw_color(0, 0, 0)
    pdf.set_line_width(0.35)
    pdf.set_dash_pattern(dash=2.0, gap=1.4)
    for (x1, y1), (x2, y2) in zip(p10_coords, p10_coords[1:], strict=False):
        pdf.line(x1, y1, x2, y2)
    pdf.set_dash_pattern()

    # Solid P50 line
    pdf.set_line_width(0.65)
    for (x1, y1), (x2, y2) in zip(p50_coords, p50_coords[1:], strict=False):
        pdf.line(x1, y1, x2, y2)

    # Square marker at min P10 trough if <= 15%
    min_stage = min(day.stages, key=lambda s: s.soc_p10_pct)
    if min_stage.soc_p10_pct <= _LOW_SOC_P10_PCT:
        mx = _x_for_km(min_stage.km_start)
        my = _y_for_soc(min_stage.soc_p10_pct)
        pdf.set_fill_color(0, 0, 0)
        pdf.rect(mx - 1.0, my - 1.0, 2.0, 2.0, style="F")

    pdf.set_dash_pattern()
    pdf.set_draw_color(0, 0, 0)
    pdf.set_y(plot_y + plot_h + 3.0)


def _render_writein_cells(pdf: FPDF, row_height: float, w_act_time: float, w_act_soc: float) -> None:
    pdf.set_fill_color(255, 255, 255)
    pdf.set_draw_color(0, 0, 0)
    pdf.set_line_width(0.3)
    pdf.cell(w_act_time, row_height, "", border=1, fill=True)
    pdf.cell(w_act_soc, row_height, "", border=1, fill=True)


def _render_pdf_run_sheet(pdf: FPDF, day: DayPlan) -> None:
    y_head = pdf.get_y()
    pdf.set_text_color(0, 0, 0)
    pdf.set_font("Helvetica", "B", 12)
    pdf.set_xy(8, y_head)
    pdf.cell(96, 6.5, _pdf_safe(f"CHRONOLOGICAL RUN SHEET ({day.summary.tz_abbr})"), border=0, align="L")

    if not day.stages:
        pdf.set_y(y_head + 7.0)
        pdf.set_font("Helvetica", "I", 11)
        pdf.cell(194, 6.5, "No stage segments recorded.", border=0, new_x="LMARGIN", new_y="NEXT")
        return

    # Table widths sum to 194 mm: 160 mm plan data + 34 mm blank write-in columns
    widths = (27.0, 51.0, 15.0, 19.0, 18.0, 30.0, 18.0, 16.0)
    w_leg, w_stage, w_eta, w_spd, w_p50, w_p10, w_act_t, w_act_s = widths

    row_height = 7.5
    stop_band_height = 8.5
    table_header_height = 7.5
    footer_ceiling = 271.0

    # Reserve extra vertical space for control-stop milestone bands
    available_after_header = max(row_height * 4, footer_ceiling - (y_head + 7.0 + table_header_height))
    num_stops = sum(1 for s in day.stages if s.is_control_stop)
    max_rows = max(4, int((available_after_header - num_stops * stop_band_height) // row_height))
    rows_to_render = _condense_day_stages(day.stages, max_rows=max_rows)

    if len(rows_to_render) < len(day.stages):
        pdf.set_font("Helvetica", "I", 8.5)
        pdf.set_xy(104, y_head + 0.8)
        pdf.cell(
            98,
            5.5,
            _pdf_safe(
                f"Showing {len(rows_to_render)} of {len(day.stages)} segments (all stops & low-SoC preserved)"
            ),
            border=0,
            align="R",
        )

    pdf.set_y(y_head + 7.0)
    headers = (
        ("Leg (km)", "L"),
        ("Stage / Route", "L"),
        ("ETA", "C"),
        ("km/h", "R"),
        ("SoC P50", "R"),
        ("SoC P10", "R"),
        ("Act. Time", "C"),
        ("Act. SoC", "C"),
    )
    pdf.set_fill_color(225, 225, 225)
    pdf.set_draw_color(0, 0, 0)
    pdf.set_line_width(0.35)
    pdf.set_font("Helvetica", "B", 9.5)
    for width, (header, align) in zip(widths, headers, strict=True):
        pdf.cell(
            width,
            table_header_height,
            _fit_text_to_width(pdf, header, width - 1.5),
            border=1,
            align=align,
            fill=True,
        )
    pdf.ln()

    for idx, stage in enumerate(rows_to_render):
        next_stage = rows_to_render[idx + 1] if idx + 1 < len(rows_to_render) else None
        is_terminal_point = (idx == len(rows_to_render) - 1) and (stage.km_end <= stage.km_start)
        eta_hhmm = _hhmm(stage.time_local)

        if stage.is_control_stop and stage.control_stop_name:
            if pdf.get_y() + stop_band_height > footer_ceiling:
                break

            # Inverted black milestone band (105 + 25 + 30 = 160 mm) + white write-in cells (34 mm)
            etd_hhmm = _hhmm(stage.control_stop_etd_local) if stage.control_stop_etd_local else eta_hhmm
            hold_min = stage.control_stop_hold_min if stage.control_stop_hold_min is not None else 30
            left_band = _pdf_safe(
                f"[CONTROL STOP] {stage.control_stop_name} (km {stage.km_start:.1f}) "
                f"| ARR {eta_hhmm} | HOLD {hold_min}m"
            )
            etd_pill = _pdf_safe(f"DEP ETD {etd_hhmm}")
            soc_band = (
                f"{stage.soc_p50_pct:.0f}%/{stage.soc_p10_pct:.0f}% [LOW SoC]"
                if stage.is_low_soc
                else f"SoC {stage.soc_p50_pct:.0f}%/{stage.soc_p10_pct:.0f}%"
            )

            pdf.set_draw_color(0, 0, 0)
            pdf.set_line_width(0.45)

            pdf.set_fill_color(0, 0, 0)
            pdf.set_text_color(255, 255, 255)
            pdf.set_font("Helvetica", "B", 8.5)
            pdf.cell(
                105.0,
                stop_band_height,
                _fit_text_to_width(pdf, left_band, 103.0),
                border=1,
                align="L",
                fill=True,
            )

            # High-contrast white DEP ETD pill inside the black band
            pdf.set_fill_color(255, 255, 255)
            pdf.set_text_color(0, 0, 0)
            pdf.set_font("Helvetica", "B", 8.5)
            pdf.cell(25.0, stop_band_height, etd_pill, border=1, align="C", fill=True)

            pdf.set_fill_color(0, 0, 0)
            pdf.set_text_color(255, 255, 255)
            pdf.set_font("Helvetica", "B", 8.5)
            pdf.cell(
                30.0,
                stop_band_height,
                _fit_text_to_width(pdf, soc_band, 28.5),
                border=1,
                align="R",
                fill=True,
            )

            pdf.set_text_color(0, 0, 0)
            _render_writein_cells(pdf, stop_band_height, w_act_t, w_act_s)
            pdf.ln()

            # Outgoing driving leg after the control stop (if there is distance ahead)
            if stage.km_end > stage.km_start and pdf.get_y() + row_height <= footer_ceiling:
                leg_label = _corridor_label(stage, next_stage)
                _render_leg_row(
                    pdf=pdf,
                    widths=widths,
                    row_height=row_height,
                    row_idx=idx,
                    km_range=f"{stage.km_start:.1f}-{stage.km_end:.1f}",
                    stage_text=leg_label,
                    time_text=etd_hhmm,
                    speed_text=f"{stage.target_speed_kmh:.1f}",
                    soc_p50_text=f"{stage.soc_p50_pct:.0f}%",
                    soc_p10_text=f"{stage.soc_p10_pct:.0f}%",
                    is_low_soc=False,
                    is_milestone=False,
                )
            continue

        if pdf.get_y() + row_height > footer_ceiling:
            break

        if is_terminal_point:
            km_range = f"km {stage.km_start:.1f}"
            stage_text = (
                f"FINISH: {day.summary.overnight_stop_location}"
                if day.summary.is_finish_day
                else f"OVERNIGHT: {day.summary.overnight_stop_location}"
            )
            speed_text = "--"
        else:
            km_range = f"{stage.km_start:.1f}-{stage.km_end:.1f}"
            stage_text = stage.stage_name
            speed_text = f"{stage.target_speed_kmh:.1f}"

        _render_leg_row(
            pdf=pdf,
            widths=widths,
            row_height=row_height,
            row_idx=idx,
            km_range=km_range,
            stage_text=stage_text,
            time_text=eta_hhmm,
            speed_text=speed_text,
            soc_p50_text=f"{stage.soc_p50_pct:.0f}%",
            soc_p10_text=f"{stage.soc_p10_pct:.0f}% [LOW SoC]"
            if stage.is_low_soc
            else f"{stage.soc_p10_pct:.0f}%",
            is_low_soc=stage.is_low_soc,
            is_milestone=is_terminal_point,
        )


def _render_leg_row(
    pdf: FPDF,
    widths: tuple[float, ...],
    row_height: float,
    row_idx: int,
    km_range: str,
    stage_text: str,
    time_text: str,
    speed_text: str,
    soc_p50_text: str,
    soc_p10_text: str,
    is_low_soc: bool,
    is_milestone: bool,
) -> None:
    w_leg, w_stage, w_eta, w_spd, w_p50, w_p10, w_act_t, w_act_s = widths
    y_row = pdf.get_y()

    if is_milestone:
        pdf.set_fill_color(230, 230, 230)
    elif row_idx % 2 == 1:
        pdf.set_fill_color(245, 245, 245)
    else:
        pdf.set_fill_color(255, 255, 255)

    pdf.set_draw_color(0, 0, 0)
    pdf.set_line_width(0.3)
    pdf.set_text_color(0, 0, 0)

    base_style = "B" if (is_low_soc or is_milestone) else ""
    pdf.set_font("Helvetica", base_style, 10.5)
    pdf.cell(
        w_leg,
        row_height,
        _fit_text_to_width(pdf, _pdf_safe(km_range), w_leg - 2.0),
        border=1,
        align="L",
        fill=True,
    )
    display_stage = re.sub(r"\s*\([^)]*\)", "", stage_text) if "->" in stage_text else stage_text
    pdf.set_font("Helvetica", base_style, 9.5)
    pdf.cell(
        w_stage,
        row_height,
        _fit_text_to_width(pdf, _pdf_safe(display_stage), w_stage - 2.0),
        border=1,
        align="L",
        fill=True,
    )
    pdf.set_font("Helvetica", base_style, 10.5)
    pdf.cell(w_eta, row_height, _pdf_safe(time_text), border=1, align="C", fill=True)

    # Elevate target speed (the primary radioed command)
    pdf.set_font("Helvetica", "B", 11.5 if speed_text != "--" else 10.5)
    pdf.cell(w_spd, row_height, _pdf_safe(speed_text), border=1, align="R", fill=True)

    pdf.set_font("Helvetica", base_style, 10.5)
    pdf.cell(w_p50, row_height, _pdf_safe(soc_p50_text), border=1, align="R", fill=True)

    if is_low_soc:
        pdf.set_fill_color(0, 0, 0)
        pdf.set_text_color(255, 255, 255)
        pdf.set_font("Helvetica", "B", 10.0)
        pdf.cell(
            w_p10,
            row_height,
            _fit_text_to_width(pdf, _pdf_safe(soc_p10_text), w_p10 - 1.5),
            border=1,
            align="R",
            fill=True,
        )
        pdf.set_text_color(0, 0, 0)
    else:
        pdf.cell(w_p10, row_height, _pdf_safe(soc_p10_text), border=1, align="R", fill=True)

    _render_writein_cells(pdf, row_height, w_act_t, w_act_s)

    # Solid black left accent bar outside table border on Low-SoC rows for glare-proof spotting
    if is_low_soc:
        pdf.set_fill_color(0, 0, 0)
        pdf.rect(5.5, y_row, 2.0, row_height, style="F")

    pdf.ln()


def _render_pdf_footer(
    pdf: FPDF,
    provenance: ExportProvenance,
    day_number: int,
    total_days: int,
) -> None:
    pdf.set_text_color(0, 0, 0)
    pdf.set_xy(8, 272.5)
    pdf.set_font("Helvetica", "I", 8.0)
    pdf.cell(
        194,
        4.0,
        _pdf_safe(
            "P50 = median forecast \u00b7 P10 = conservative (10th pct) cloud risk "
            "\u00b7 [LOW SoC]: P50 <= 20% or P10 <= 15%"
        ),
        border=0,
        align="C",
    )

    pdf.set_draw_color(0, 0, 0)
    pdf.set_line_width(0.3)
    pdf.line(8, 278, 202, 278)

    forecast_str = provenance.forecast_issued_utc or "N/A"
    footer_text = _pdf_safe(
        f"Plan: {_short_hash(provenance.plan_id)} \u00b7 "
        f"Forecast: {forecast_str} \u00b7 "
        f"Car: {_short_hash(provenance.car_profile_hash)} \u00b7 "
        f"Git: {_short_hash(provenance.git_sha)} \u00b7 "
        f"Day {day_number} of {total_days}"
    )
    pdf.set_xy(8, 279.5)
    pdf.set_font("Helvetica", "", 8.5)
    pdf.multi_cell(194, 4.2, footer_text, border=0, align="C")


def render_plan_pdf(bundle: PlanExportBundle) -> bytes:
    """Render a chase-car-ready black-and-white printable PDF (strictly 1 page per race day)."""
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=False)
    pdf.set_margins(left=8, top=10, right=8)

    total_days = len(bundle.days)
    for day in bundle.days:
        pdf.add_page()
        _render_pdf_day_header(pdf, day.summary, bundle.provenance, total_days)
        _render_pdf_summary_strip(pdf, day.summary)
        _render_pdf_soc_profile(pdf, day)
        _render_pdf_run_sheet(pdf, day)
        _render_pdf_footer(pdf, bundle.provenance, day.summary.day_number, total_days)

    return bytes(pdf.output())
