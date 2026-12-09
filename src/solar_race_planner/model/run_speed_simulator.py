# Run the constant-speed simulator (MOD-04): print the tables and draw the plots.
# Made-up segments, no data and no network. Change the settings below, then run from the repo root:
#
#   python -m solar_race_planner.model.run_speed_simulator
#
# Needs matplotlib and pvlib (the dev and model extras: pip install -e ".[dev,model]").

import matplotlib.pyplot as plt
import pandas as pd

from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.speed_simulator import SimResult, simulate_constant_speed

# ---------------------------------------------------------------- settings: change these
SPEEDS_KMH = [60.0, 70.0, 80.0, 90.0, 100.0]
START_SOC = 1.0  # battery at the start, 0..1
GHI_W_M2 = 800.0  # sun, W/m^2 (0 = no sun)
TEMP_C = 25.0  # air temperature, C

# Segments in driving order: same length, different slopes.
SEGMENTS = pd.DataFrame(
    {
        "length_m": [50_000.0, 50_000.0, 50_000.0, 50_000.0],
        "grade": [0.0, 0.02, -0.02, 0.04],  # rise / run, + uphill
        "headwind_ms": [0.0, 0.0, 0.0, 0.0],  # + against the car, - behind it
    }
)

SHOW_TABLES = True
SHOW_PLOTS = True
SAVE_PLOT_TO = None  # e.g. "data/speed_simulator.png" (data/ is git-ignored); None = don't save

# ---------------------------------------------------------------- plot style
# One colour per speed, in a fixed order, so a speed keeps its colour in every panel.
SERIES_COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17"]
TEXT = "#191919"
TEXT_MUTED = "#666666"
GRID = "#e6e6e6"
TERRAIN = "#b8b8b8"


def color_for(i: int) -> str:
    return SERIES_COLORS[i % len(SERIES_COLORS)]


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


# ---------------------------------------------------------------- tables
def segment_table(result: SimResult) -> pd.DataFrame:
    # The simulator's rows with readable units, next to each segment's slope and wind.
    rows = result.segments
    inputs = SEGMENTS.iloc[: len(rows)].reset_index(drop=True)
    return pd.DataFrame(
        {
            "seg": range(1, len(rows) + 1),
            "grade %": inputs["grade"] * 100,
            "wind m/s": inputs["headwind_ms"],
            "km": rows["km_end"],
            "time min": rows["time_s"] / 60,
            "drive Wh": rows["out_wh"],
            "sun Wh": rows["in_wh"],
            "battery Wh": rows["battery_wh"],  # + charges, - drains
            "SoC %": rows["soc"] * 100,
        }
    )


def summary_table(results: list[SimResult]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "km/h": [r.speed_kmh for r in results],
            "finished": [r.finished for r in results],
            "stop km": [r.stop_km for r in results],
            "time min": [r.time_s / 60 for r in results],
            "SoC %": [r.final_soc * 100 for r in results],
        }
    )


def print_tables(car: CarConfig, results: list[SimResult]) -> None:
    pd.set_option("display.float_format", "{:.1f}".format)
    pd.set_option("display.width", 120)
    print(
        f"Car: {car.name}, {car.mass_kg:.0f} kg, CdA {car.cda_m2}, battery {car.battery.capacity_wh:.0f} Wh, "
        f"min SoC {car.battery.min_soc:.0%}"
    )
    print(f"Start SoC {START_SOC:.0%}, sun {GHI_W_M2:.0f} W/m^2, {len(SEGMENTS)} segments\n")

    for r in results:
        print(f"=== {r.speed_kmh:g} km/h ===")
        if r.segments.empty:
            print("(no segment completed)")
        else:
            print(segment_table(r).to_string(index=False))
        if r.finished:
            print(f"-> finished in {r.time_s / 60:.1f} min with SoC {r.final_soc:.0%}\n")
        else:
            print(f"-> battery empty at km {r.stop_km:.1f}, after {r.time_s / 60:.1f} min\n")

    print("=== Summary ===")
    print(summary_table(results).to_string(index=False, na_rep="-"))


# ---------------------------------------------------------------- plots
def route_km() -> list[float]:
    # Segment boundaries in km, starting at 0.
    km = [0.0]
    for length_m in SEGMENTS["length_m"]:
        km.append(km[-1] + length_m / 1000)
    return km


def soc_curve(result: SimResult) -> tuple[list[float], list[float]]:
    # SoC in % at the start, at each segment end, and at the stop if the battery ran out.
    km = [0.0] + result.segments["km_end"].to_list()
    soc = [START_SOC * 100] + (result.segments["soc"] * 100).to_list()
    if not result.finished:
        km.append(result.stop_km)
        soc.append(result.final_soc * 100)
    return km, soc


def plot_elevation(ax: plt.Axes) -> None:
    # Height profile from the slopes, so the battery curve can be read against the terrain.
    km = route_km()
    height = [0.0]
    for length_m, grade in zip(SEGMENTS["length_m"], SEGMENTS["grade"], strict=True):
        height.append(height[-1] + grade * length_m)
    ax.fill_between(km, height, min(height), color=TERRAIN, alpha=0.35, linewidth=0)
    ax.plot(km, height, color=TEXT_MUTED, linewidth=2)
    for i, grade in enumerate(SEGMENTS["grade"]):
        mid = (km[i] + km[i + 1]) / 2
        ax.annotate(
            f"{grade * 100:+.0f} %",
            (mid, (height[i] + height[i + 1]) / 2),
            textcoords="offset points",
            xytext=(0, 8),
            ha="center",
            fontsize=9,
            color=TEXT_MUTED,
        )
    ax.set_xlim(0, km[-1])
    style_axis(ax, "Route profile", "km", "height m")


def plot_soc(ax: plt.Axes, car: CarConfig, results: list[SimResult]) -> None:
    min_soc = car.battery.min_soc * 100
    for i, r in enumerate(results):
        km, soc = soc_curve(r)
        ax.plot(km, soc, color=color_for(i), linewidth=2, label=f"{r.speed_kmh:g} km/h")
        if not r.finished:
            # Where the battery ran out: a marker with a light ring so it stands off the lines.
            ax.plot(
                r.stop_km,
                min_soc,
                marker="X",
                markersize=10,
                color=color_for(i),
                markeredgecolor="white",
                markeredgewidth=1.5,
                zorder=5,
            )
    ax.axhline(min_soc, color=TEXT_MUTED, linewidth=1, linestyle="--")
    ax.annotate(
        f"battery floor {min_soc:.0f} %",
        (0, min_soc),
        textcoords="offset points",
        xytext=(4, 4),
        fontsize=9,
        color=TEXT_MUTED,
    )
    ax.set_ylim(0, 105)
    ax.set_xlim(0, route_km()[-1])
    style_axis(ax, "Battery along the route  (X = battery empty)", "km", "state of charge %")
    ax.legend(frameon=False, labelcolor=TEXT, fontsize=9, loc="upper left", bbox_to_anchor=(1.01, 1))


def plot_distance(ax: plt.Axes, results: list[SimResult]) -> None:
    # How far each speed gets: the whole route, or the km where the battery ran out.
    total_km = route_km()[-1]
    labels = [f"{r.speed_kmh:g}" for r in results]
    reached = [total_km if r.finished else r.stop_km for r in results]
    bars = ax.bar(labels, reached, color=[color_for(i) for i in range(len(results))], width=0.6)
    for bar, r in zip(bars, results, strict=True):
        text = "finish" if r.finished else f"{r.stop_km:.0f} km"
        ax.annotate(
            text,
            (bar.get_x() + bar.get_width() / 2, bar.get_height()),
            textcoords="offset points",
            xytext=(0, 4),
            ha="center",
            fontsize=9,
            color=TEXT,
        )
    ax.set_ylim(0, total_km * 1.12)
    style_axis(ax, "How far each speed gets", "speed km/h", "km")


def plot_time(ax: plt.Axes, results: list[SimResult]) -> None:
    # Driving time until the finish or until the battery ran out.
    labels = [f"{r.speed_kmh:g}" for r in results]
    minutes = [r.time_s / 60 for r in results]
    bars = ax.bar(labels, minutes, color=[color_for(i) for i in range(len(results))], width=0.6)
    for bar, m in zip(bars, minutes, strict=True):
        ax.annotate(
            f"{m:.0f} min",
            (bar.get_x() + bar.get_width() / 2, bar.get_height()),
            textcoords="offset points",
            xytext=(0, 4),
            ha="center",
            fontsize=9,
            color=TEXT,
        )
    ax.set_ylim(0, max(minutes) * 1.12)
    style_axis(ax, "Driving time (to the finish or the stop)", "speed km/h", "minutes")


def plot_all(car: CarConfig, results: list[SimResult]) -> plt.Figure:
    fig = plt.figure(figsize=(13, 8), constrained_layout=True)
    grid = fig.add_gridspec(3, 2, height_ratios=[1, 2.2, 1.6])
    plot_elevation(fig.add_subplot(grid[0, :]))
    plot_soc(fig.add_subplot(grid[1, :]), car, results)
    plot_distance(fig.add_subplot(grid[2, 0]), results)
    plot_time(fig.add_subplot(grid[2, 1]), results)
    fig.suptitle(
        f"Constant-speed simulator: start {START_SOC:.0%}, sun {GHI_W_M2:.0f} W/m², {car.name}",
        color=TEXT,
        fontsize=13,
    )
    return fig


# ---------------------------------------------------------------- run
def main() -> None:
    car = CarConfig.from_yaml()
    results = [
        simulate_constant_speed(car, SEGMENTS, speed, START_SOC, GHI_W_M2, TEMP_C) for speed in SPEEDS_KMH
    ]

    if SHOW_TABLES:
        print_tables(car, results)

    if SHOW_PLOTS or SAVE_PLOT_TO:
        fig = plot_all(car, results)
        if SAVE_PLOT_TO:
            fig.savefig(SAVE_PLOT_TO, dpi=150)
            print(f"\nPlot saved to {SAVE_PLOT_TO}")
        if SHOW_PLOTS:
            plt.show()


if __name__ == "__main__":
    main()
