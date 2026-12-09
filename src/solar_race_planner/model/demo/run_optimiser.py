# Run the speed optimiser (MOD-06) on a made-up route: print the plan and draw it, next to constant
# speeds driven through the same race rules. No data and no network: a road as long as the race
# route (speed limits 110 in the north, 100 in the south, 60 through each control-stop town), the
# race rules from configs/race.bwsc.yaml, the car profile and a clear sky. Run from the repo root:
#
#   python -m solar_race_planner.model.demo.run_optimiser
#
# Needs matplotlib and pvlib (the dev and model extras: pip install -e ".[dev,model]").

import time
from datetime import date, timedelta
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import yaml

from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.model import sun_position
from solar_race_planner.model.optimiser import Plan, optimise
from solar_race_planner.model.race_rules import RaceRules

# ---------------------------------------------------------------- settings: change these
FIRST_DAY = date(2027, 8, 22)  # the start in Darwin, 08:00 local time
START_SOC = 1.0  # battery at the start, 0..1
SUN_FACTOR = 1.0  # 1 = clear sky all race, 0.5 = half of it (clouds)
TEMP_C = 25.0  # air temperature
WIND_MS = 4.0  # wind at 10 m
WIND_FROM_DEG = 135.0  # where it blows from: 135 = the south-east trade wind, a headwind going south
TOWN_KMH = 60.0  # speed limit for 2 km either side of each control stop
CONSTANT_SPEEDS_KMH = [60.0, 62.0, 63.0, 64.0, 65.0]  # compared with the optimiser
CAR_FILE = Path("configs/car.reference.yaml")
RACE_FILE = Path("configs/race.bwsc.yaml")

SHOW_TABLES = True
SHOW_PLOTS = True
SAVE_PLOT_TO = None  # e.g. "data/optimiser.png" (data/ is git-ignored); None = don't save

# ---------------------------------------------------------------- plot style (as run_speed_simulator)
OPTIMISER_COLOR = "#257de0"
CONSTANT_COLOR = "#f47230"
TEXT = "#191919"
TEXT_MUTED = "#666666"
GRID = "#e6e6e6"
REFERENCE = "#9a9a9a"  # speed limit, battery floor


# ---------------------------------------------------------------- the made-up route and weather
def make_segments(rules: RaceRules) -> pd.DataFrame:
    # 100 m segments from the start to the finish, in a straight line from Darwin to Adelaide
    finish = rules.finish.km
    n = int(np.ceil(finish * 10))
    km_start = np.arange(n) / 10
    km_end = np.minimum((np.arange(n) + 1) / 10, finish)
    along = (km_start + km_end) / 2 / finish
    border_km = rules.zones[0].until_km
    limit = np.where(km_start < border_km, 110.0, 100.0)  # Northern Territory, then South Australia
    for stop in rules.stops:
        limit[np.abs(km_start - stop.km) < 2] = TOWN_KMH
    return pd.DataFrame(
        {
            "segment_id": np.arange(n),
            "km_start": km_start,
            "km_end": km_end,
            "lat": -12.46 + along * (-34.93 + 12.46),
            "lon": 130.84 + along * (138.62 - 130.84),
            "heading_deg": 165.0,  # roughly south-south-east
            "speed_limit_kmh": limit,
        }
    )


class ClearSky:
    # Weather the optimiser can read like SegmentWeather (WX-06): a clear sky (Haurwitz:
    # GHI = 1098 cos(z) exp(-0.057 / cos(z)), z the sun's zenith) times SUN_FACTOR, and steady air
    def __init__(self, segments: pd.DataFrame):
        self.where = segments.set_index("segment_id")[["lat", "lon"]]

    def interpolate(self, segment_ids, arrival_times) -> pd.DataFrame:
        place = self.where.loc[np.asarray(segment_ids)]
        zenith, _ = sun_position(arrival_times, place.lat.to_numpy(), place.lon.to_numpy())
        cos_z = np.cos(np.radians(zenith))
        up = cos_z > 0.01
        ghi = np.zeros(len(cos_z))
        ghi[up] = 1098 * cos_z[up] * np.exp(-0.057 / cos_z[up]) * SUN_FACTOR
        n = len(ghi)
        return pd.DataFrame(
            {
                "segment_id": np.asarray(segment_ids),
                "shortwave_radiation": ghi,
                "temperature_2m": np.full(n, TEMP_C),
                "wind_speed_10m": np.full(n, WIND_MS),
                "wind_direction_10m": np.full(n, WIND_FROM_DEG),
            }
        )


# ---------------------------------------------------------------- tables
def summary_table(plans: dict[str, Plan | None], tz) -> pd.DataFrame:
    rows = []
    for name, plan in plans.items():
        if plan is None:
            rows.append({"plan": name, "finish (local)": "battery runs flat", "total": "", "final SoC": ""})
            continue
        rows.append(
            {
                "plan": name,
                "finish (local)": pd.Timestamp(plan.finish_utc).tz_convert(tz).strftime("%a %d %H:%M"),
                "total": duration(plan.total_time),
                "final SoC": f"{plan.final_soc:.1%}",
            }
        )
    return pd.DataFrame(rows)


def duration(total: timedelta) -> str:
    return f"{total.days} d {total.seconds // 3600:02d}:{total.seconds % 3600 // 60:02d}"


def stops_table(plan: Plan, tz) -> pd.DataFrame:
    stops = plan.stops
    return pd.DataFrame(
        {
            "kind": stops.kind,
            "km": stops.km.round(1),
            "from": stops.start_utc.dt.tz_convert(tz).dt.strftime("%a %H:%M"),
            "until": stops.end_utc.dt.tz_convert(tz).dt.strftime("%a %H:%M"),
            "SoC before": stops.soc_start.map("{:.1%}".format),
            "SoC after": stops.soc_end.map("{:.1%}".format),
        }
    )


def days_table(plan: Plan, tz) -> pd.DataFrame:
    # Per race day: where the car starts and stops, and its average driving speed
    seg = plan.segments.assign(day=plan.segments.arrival_utc.dt.tz_convert(tz).dt.date)
    seg["hours"] = (seg.km_end - seg.km_start) / seg.speed_kmh
    days = seg.groupby("day").agg(
        from_km=("km_start", "first"), to_km=("km_end", "last"), hours=("hours", "sum")
    )
    days["avg km/h"] = ((days.to_km - days.from_km) / days.hours).round(1)
    days["driving h"] = days.hours.round(2)
    return days[["from_km", "to_km", "driving h", "avg km/h"]].round(1)


# ---------------------------------------------------------------- plots
def style_axis(ax: plt.Axes, title: str, xlabel: str, ylabel: str) -> None:
    ax.set_title(title, loc="left", fontsize=11, color=TEXT, fontweight="bold")
    ax.set_xlabel(xlabel, color=TEXT_MUTED)
    ax.set_ylabel(ylabel, color=TEXT_MUTED)
    ax.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
    ax.tick_params(colors=TEXT_MUTED)


def driving_hours(plan: Plan) -> np.ndarray:
    # Hours from the start to each segment's end with the nights left out: driving and control stops
    arrival = plan.segments.arrival_utc
    hours = ((arrival - pd.Timestamp(plan.start_utc)) / pd.Timedelta(hours=1)).to_numpy()
    for _, night in plan.stops[plan.stops.kind == "night"].iterrows():
        parked = (night.end_utc - night.start_utc) / pd.Timedelta(hours=1)
        hours = hours - np.where(arrival >= night.end_utc, parked, 0.0)
    return hours


def minutes(m: float) -> str:
    return f"{m:+.0f} min" if abs(m) < 90 else f"{m / 60:+.1f} h"


def cut_longest(rows: list[tuple[str, float, str, str]]) -> list[tuple[str, float, str, str]]:
    # When one bar is over 4 times the next longest (too slow costs a whole extra night), draw it
    # twice the next one's length so the others stay readable; its label keeps the true value
    values = sorted((value for _, value, _, _ in rows), reverse=True)
    if len(values) < 2 or values[1] <= 0 or values[0] <= 4 * values[1]:
        return rows
    cap = 2 * values[1]
    return [
        (name, cap, f"{label} (bar cut)", color) if value > cap else (name, value, label, color)
        for name, value, label, color in rows
    ]


def bars(ax: plt.Axes, rows: list[tuple[str, float, str, str]]) -> None:
    # One horizontal bar per (name, value, label, colour), top to bottom, the label at the bar's end
    values = np.array([value for _, value, _, _ in rows])
    y = np.arange(len(rows))
    ax.barh(y, values, height=0.6, color=[color for *_, color in rows])
    ax.set_yticks(y, [name for name, *_ in rows], color=TEXT)
    ax.invert_yaxis()  # the first row on top
    for yi, (_, value, label, _) in enumerate(rows):
        ax.annotate(
            label,
            (value, yi),
            xytext=(4, 0),
            textcoords="offset points",
            va="center",
            color=TEXT if value > 0 else TEXT_MUTED,
        )
    ax.set_xlim(min(0.0, values.min()), max(1.0, values.max()) * 1.35)  # room for the labels
    ax.grid(False, axis="y")
    ax.tick_params(axis="y", length=0)


def plot_all(car: CarConfig, plans: dict[str, Plan | None], best: str | None) -> plt.Figure:
    # Top: the time each constant speed loses against the optimiser, and the battery each leaves
    # unused at the finish. Middle: how far ahead the optimiser is of the best constant speed, km by
    # km. Bottom: the speed and the battery of the two along the route.
    plan = plans["optimiser"]
    constant = plans[best] if best else None
    others = {name: p for name, p in plans.items() if name != "optimiser"}
    floor = car.battery.min_soc * 100

    fig = plt.figure(figsize=(13, 10), constrained_layout=True)
    grid = fig.add_gridspec(3, 2, height_ratios=[0.8, 1, 1])
    lost_ax, left_ax = fig.add_subplot(grid[0, 0]), fig.add_subplot(grid[0, 1])
    lead_ax = fig.add_subplot(grid[1, :])
    speed_ax, soc_ax = fig.add_subplot(grid[2, 0]), fig.add_subplot(grid[2, 1])

    flat = (0.0, "battery runs flat", REFERENCE)
    lost, left = [], [("optimiser", plan.final_soc * 100, f"{plan.final_soc:.1%}", OPTIMISER_COLOR)]
    for name, p in others.items():
        if p is None:
            lost.append((name, *flat))
            left.append((name, *flat))
            continue
        late = (p.total_time - plan.total_time).total_seconds() / 60
        lost.append((name, late, minutes(late), CONSTANT_COLOR))
        left.append((name, p.final_soc * 100, f"{p.final_soc:.1%}", CONSTANT_COLOR))
    style_axis(
        lost_ax, f"Time lost against the optimiser ({duration(plan.total_time)} in all)", "minutes", ""
    )
    bars(lost_ax, cut_longest(lost))
    style_axis(left_ax, f"Battery left at the finish (dotted: the {floor:.0f} % floor)", "SoC, %", "")
    bars(left_ax, left)
    left_ax.axvline(floor, color=REFERENCE, linewidth=1, linestyle=":")

    seg = plan.segments
    if constant is None:
        lead_ax.text(0.5, 0.5, "every constant speed runs the battery flat", ha="center", color=TEXT_MUTED)
        lead_ax.set_axis_off()
    else:
        km = seg.km_end.to_numpy()
        theirs = np.interp(km, constant.segments.km_end, driving_hours(constant))
        ahead = (theirs - driving_hours(plan)) * 60
        lead_ax.axhline(0, color=REFERENCE, linewidth=1)
        lead_ax.fill_between(km, 0, ahead, where=ahead >= 0, color=OPTIMISER_COLOR, alpha=0.15)
        lead_ax.fill_between(km, 0, ahead, where=ahead < 0, color=CONSTANT_COLOR, alpha=0.15)
        lead_ax.plot(km, ahead, color=OPTIMISER_COLOR, linewidth=2)
        lead_ax.plot(km[-1], ahead[-1], "o", color=OPTIMISER_COLOR)
        lead_ax.annotate(
            f"{minutes(ahead[-1])} at the finish",
            (km[-1], ahead[-1]),
            xytext=(0, 22),
            textcoords="offset points",
            ha="right",
            color=TEXT,
        )
        lead_ax.set_ylim(top=max(ahead.max(), 1.0) * 1.3)  # room for the label
        style_axis(
            lead_ax,
            f"Minutes the optimiser is ahead of {best} at each km (driving time: nights left out)",
            "km",
            "minutes ahead",
        )

    speed_ax.step(
        seg.km_start, seg.speed_kmh, where="post", color=OPTIMISER_COLOR, linewidth=1.5, label="optimiser"
    )
    soc_ax.plot(seg.km_end, seg.soc * 100, color=OPTIMISER_COLOR, linewidth=2, label="optimiser")
    speeds = seg.speed_kmh
    if constant is not None:
        line = {"color": CONSTANT_COLOR, "linewidth": 1.5, "linestyle": "--", "label": best}
        speed_ax.step(constant.segments.km_start, constant.segments.speed_kmh, where="post", **line)
        soc_ax.plot(constant.segments.km_end, constant.segments.soc * 100, **line)
        speeds = pd.concat([speeds, constant.segments.speed_kmh])
    style_axis(speed_ax, f"Target speed along the route (towns: {TOWN_KMH:g} km/h limit)", "km", "km/h")
    speed_ax.set_ylim(speeds.min() - 10, speeds.max() + 12)  # room on top for the legend
    speed_ax.legend(frameon=False, loc="upper center", ncols=2)
    soc_ax.axhline(floor, color=REFERENCE, linewidth=1, linestyle=":")
    style_axis(soc_ax, "Battery along the route (nights charge it)", "km", "SoC, %")
    soc_ax.set_ylim(0, 105)
    soc_ax.legend(frameon=False, loc="upper right")
    return fig


# ---------------------------------------------------------------- main
RULES = RaceRules.from_config(yaml.safe_load(RACE_FILE.read_text(encoding="utf-8")))  # official km
SEGMENTS = make_segments(RULES)


def main() -> None:
    car = CarConfig.from_yaml(CAR_FILE)
    weather = ClearSky(SEGMENTS)
    start = RULES.race_start_utc(FIRST_DAY)
    tz = RULES.clock(RULES.start.km)

    # Nothing else prints for about a minute, so say what is running
    print(f"Planning {RULES.finish.km:g} km with the optimiser (15-30 s)...", flush=True)
    t0 = time.perf_counter()
    plan = optimise(car, SEGMENTS, weather, RULES, start, START_SOC)
    took = time.perf_counter() - t0

    plans: dict[str, Plan | None] = {"optimiser": plan}
    for kmh in CONSTANT_SPEEDS_KMH:
        print(f"Driving it at a constant {kmh:g} km/h...", flush=True)
        try:  # a constant speed is the optimiser with one speed to choose from
            plans[f"constant {kmh:g} km/h"] = optimise(
                car, SEGMENTS, weather, RULES, start, START_SOC, speeds_kmh=[kmh]
            )
        except ValueError:
            plans[f"constant {kmh:g} km/h"] = None
    finished = {name: p for name, p in plans.items() if p is not None and name != "optimiser"}
    best = min(finished, key=lambda name: finished[name].total_time) if finished else None

    if SHOW_TABLES:
        print(f"{len(SEGMENTS)} segments, {RULES.finish.km:g} km; the optimiser took {took:.1f} s\n")
        print(summary_table(plans, tz).to_string(index=False), "\n")
        print("Stops (local time):")
        print(stops_table(plan, tz).to_string(index=False), "\n")
        print("Race days:")
        print(days_table(plan, tz).to_string())

    if SHOW_PLOTS or SAVE_PLOT_TO:
        fig = plot_all(car, plans, best)
        if SAVE_PLOT_TO:
            fig.savefig(SAVE_PLOT_TO, dpi=130)
        if SHOW_PLOTS:
            plt.show()


if __name__ == "__main__":
    main()
