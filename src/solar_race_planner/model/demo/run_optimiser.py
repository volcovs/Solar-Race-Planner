# Run the speed optimiser (MOD-06) on a made-up route: print the plan and draw it, next to constant
# speeds driven through the same race rules. No data and no network: a road as long as the race
# route (speed limits 110 in the north, 100 in the south, 60 through each control-stop town), the
# race rules from configs/race.bwsc.yaml, the car profile and a clear sky. Run from the repo root:
#
#   python -m solar_race_planner.model.demo.run_optimiser
#
# Needs matplotlib and pvlib (the dev and model extras: pip install -e ".[dev,model]").

import time
from datetime import date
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
        total = plan.total_time
        rows.append(
            {
                "plan": name,
                "finish (local)": pd.Timestamp(plan.finish_utc).tz_convert(tz).strftime("%a %d %H:%M"),
                "total": f"{total.days} d {total.seconds // 3600:02d}:{total.seconds % 3600 // 60:02d}",
                "final SoC": f"{plan.final_soc:.1%}",
            }
        )
    return pd.DataFrame(rows)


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


def plot_all(car: CarConfig, plan: Plan, constant: Plan | None, constant_name: str) -> plt.Figure:
    fig, (speed_ax, soc_ax, time_ax) = plt.subplots(3, 1, figsize=(11, 10), constrained_layout=True)
    seg = plan.segments

    speed_ax.step(
        seg.km_start, seg.speed_kmh, where="post", color=OPTIMISER_COLOR, linewidth=2, label="optimiser"
    )
    speed_ax.step(
        SEGMENTS.km_start,
        SEGMENTS.speed_limit_kmh,
        where="post",
        color=REFERENCE,
        linewidth=1,
        label="speed limit",
    )
    style_axis(speed_ax, "Target speed along the route", "km", "km/h")
    speed_ax.legend(frameon=False, loc="center right")
    speed_ax.set_ylim(40, 115)

    soc_ax.plot(seg.km_end, seg.soc * 100, color=OPTIMISER_COLOR, linewidth=2, label="optimiser")
    if constant is not None:
        soc_ax.plot(
            constant.segments.km_end,
            constant.segments.soc * 100,
            color=CONSTANT_COLOR,
            linewidth=2,
            linestyle="--",
            label=constant_name,
        )
    soc_ax.axhline(car.battery.min_soc * 100, color=REFERENCE, linewidth=1, linestyle=":")
    soc_ax.annotate(
        "battery floor",
        (0, car.battery.min_soc * 100),
        xytext=(4, 4),
        textcoords="offset points",
        color=TEXT_MUTED,
    )
    soc_ax.set_ylim(0, 105)
    style_axis(soc_ax, "Battery along the route (nights charge it where the car stops)", "km", "SoC, %")
    soc_ax.legend(frameon=False, loc="upper right")

    def progress(p: Plan) -> tuple[np.ndarray, np.ndarray]:
        hours = (p.segments.arrival_utc - pd.Timestamp(p.start_utc)).dt.total_seconds() / 3600
        return np.r_[0.0, hours.to_numpy()], np.r_[p.segments.km_start.iloc[0], p.segments.km_end.to_numpy()]

    time_ax.plot(*progress(plan), color=OPTIMISER_COLOR, linewidth=2, label="optimiser")
    if constant is not None:
        time_ax.plot(
            *progress(constant), color=CONSTANT_COLOR, linewidth=2, linestyle="--", label=constant_name
        )
    style_axis(time_ax, "Where the car is (flat: nights and control stops)", "hours since the start", "km")
    time_ax.legend(frameon=False, loc="lower right")
    return fig


# ---------------------------------------------------------------- main
RULES = RaceRules.from_config(yaml.safe_load(RACE_FILE.read_text(encoding="utf-8")))  # official km
SEGMENTS = make_segments(RULES)


def main() -> None:
    car = CarConfig.from_yaml(CAR_FILE)
    weather = ClearSky(SEGMENTS)
    start = RULES.race_start_utc(FIRST_DAY)
    tz = RULES.clock(RULES.start.km)

    t0 = time.perf_counter()
    plan = optimise(car, SEGMENTS, weather, RULES, start, START_SOC)
    took = time.perf_counter() - t0

    plans: dict[str, Plan | None] = {"optimiser": plan}
    for kmh in CONSTANT_SPEEDS_KMH:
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
        fig = plot_all(car, plan, finished.get(best), best or "")
        if SAVE_PLOT_TO:
            fig.savefig(SAVE_PLOT_TO, dpi=130)
        if SHOW_PLOTS:
            plt.show()


if __name__ == "__main__":
    main()
