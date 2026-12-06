"""Race-rule engine (MOD-05): when the car may drive, where it stops and when it can charge.

The simulator (MOD-04) and the optimiser (MOD-06) ask one question, `RaceRules.next_event`: the car is
at `km` at time `t`; what happens next?

- DRIVE: drive until the driving window closes (`end_utc`) or the car reaches `until_km`, whichever
  comes first. `until_km` is the next control stop, the finish, or a border where the local clock
  changes (there the window may close at another UTC time). Driving on after the window closes is
  allowed but delays the next morning's start; `allowance_until_utc` ends the cheaper part of that.
- CONTROL_STOP: the car is at a control stop and may leave at `end_utc`. Stop time counts only inside
  the driving window: a car that arrives late in the day serves the rest the next morning.
- NIGHT: the car stays where it is until `end_utc`, the next window's start plus any penalty.
- FINISH: the car has reached the finish.

While the car is stopped, `charging` lists the periods when the battery pack is unsealed (the driving
window and the static charging windows), so the array may charge it.

Times: the rules use the local clock where the car is (zones by km in the race config); every time
going in or out is timezone-aware UTC. The engine keeps no state: the caller keeps the clock, the km
and the number of control stops served, and calls `next_event` again when the car gets somewhere or
an event ends.

Inputs: the race config, and each control stop's route km from data/route/control_stops.parquet
(DAT-03) when it exists; otherwise the official km from the config.

Not modelled: no driving after sunset, control-stop closing times, the penalty for starting early.
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from itertools import pairwise
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yaml

RACE_CONFIG = Path("configs/race.bwsc.yaml")
CONTROL_STOPS = Path("data/route/control_stops.parquet")
KM_TOLERANCE = 0.001  # 1 m: a car this close to a control stop, a border or the finish has reached it

Span = tuple[datetime, datetime]  # (from, until), UTC


class Kind(StrEnum):
    DRIVE = "drive"
    CONTROL_STOP = "control_stop"
    NIGHT = "night"
    FINISH = "finish"


@dataclass(frozen=True)
class Place:
    name: str
    km: float


@dataclass(frozen=True)
class Zone:
    region: str
    until_km: float  # where the next zone starts; inf for the last one
    tz: ZoneInfo


@dataclass(frozen=True)
class Event:
    """What happens next. Times are UTC."""

    kind: Kind
    start_utc: datetime
    end_utc: datetime  # DRIVE: the window closes; CONTROL_STOP and NIGHT: the car may drive again
    place: str | None = None  # DRIVE: where `until_km` is; CONTROL_STOP and FINISH: where the car is
    until_km: float | None = None  # DRIVE: drive at most to here
    allowance_until_utc: datetime | None = None  # DRIVE: the end of the cheaper overtime
    charging: tuple[Span, ...] = ()  # CONTROL_STOP and NIGHT: when the array may charge the pack
    penalty: timedelta = timedelta(0)  # CONTROL_STOP and NIGHT: for driving past the window, in end_utc


@dataclass(frozen=True)
class RaceRules:
    drive_from: time  # the driving window, local clock
    drive_until: time
    allowance: timedelta  # overtime that costs `penalty_within` per minute; after it, `penalty_beyond`
    penalty_within: float
    penalty_beyond: float
    stop_duration: timedelta  # each control stop
    start: Place
    stops: tuple[Place, ...]  # control stops in race order
    finish: Place
    unsealed: tuple[tuple[time, time], ...]  # local clock: the pack may be charged (sorted, no overlaps)
    zones: tuple[Zone, ...]  # local clocks, north to south

    @classmethod
    def from_config(
        cls, race: dict, stops_km: Mapping[str, float] | None = None, finish_km: float | None = None
    ) -> "RaceRules":
        """Rules from the race config (the parsed YAML).

        stops_km: each control stop's km by name (route km from control_stops.parquet); default: the
        official km in the config. finish_km: the finish on the same scale; default: the official km.
        """
        drive_from, drive_until = (_clock(c) for c in race["driving_window"])
        windows = [(_clock(a), _clock(b)) for a, b in race["static_charging_windows"]]
        if any(a >= b for a, b in [(drive_from, drive_until), *windows]):
            raise ValueError("the driving and charging windows must each start before they end, in one day")

        stops = []
        for stop in race["control_stops"]:
            name = stop["name"]
            if stops_km is not None and name not in stops_km:
                raise ValueError(f"control stop {name!r} has no route km")
            stops.append(Place(name, float(stop["km"] if stops_km is None else stops_km[name])))
        start, finish = race["route"]["start"], race["route"]["finish"]
        start = Place(start["name"], float(start["km"]))
        finish = Place(finish["name"], float(finish["km"] if finish_km is None else finish_km))
        kms = [start.km, *(s.km for s in stops), finish.km]
        if any(a >= b for a, b in pairwise(kms)):
            raise ValueError("control stops must be in race order, between the start and the finish")

        zones = [
            Zone(z["region"], float(z.get("until_km", math.inf)), ZoneInfo(z["timezone"]))
            for z in race["clock"]
        ]
        ends = [z.until_km for z in zones]
        if not zones or any(a >= b for a, b in pairwise(ends)) or ends[-1] != math.inf:
            raise ValueError("clock zones must go north to south, and only the last one has no until_km")

        end_of_day = race["end_of_day"]
        return cls(
            drive_from=drive_from,
            drive_until=drive_until,
            allowance=timedelta(minutes=end_of_day["allowance_minutes"]),
            penalty_within=float(end_of_day["penalty_within"]),
            penalty_beyond=float(end_of_day["penalty_beyond"]),
            stop_duration=timedelta(minutes=race["control_stop_minutes"]),
            start=start,
            stops=tuple(stops),
            finish=finish,
            unsealed=_merge([(drive_from, drive_until), *windows]),
            zones=tuple(zones),
        )

    def clock(self, km: float) -> ZoneInfo:
        """The local clock where a car at `km` is; at a border, the side it came from."""
        return self._clocks(km)[0]

    def local_time(self, t_utc: datetime, km: float) -> datetime:
        """`t_utc` on the local clock at `km`."""
        return _utc(t_utc).astimezone(self.clock(km))

    def race_start_utc(self, first_day: date) -> datetime:
        """When the driving window opens at the start on the first day."""
        return _utc_at(first_day, self.drive_from, self.clock(self.start.km))

    def overtime_penalty(self, overtime: timedelta) -> timedelta:
        """Penalty for driving `overtime` past the window's end; it delays the next morning's start."""
        overtime = max(overtime, timedelta(0))
        within = min(overtime, self.allowance)
        return within * self.penalty_within + (overtime - within) * self.penalty_beyond

    def charging(self, start_utc: datetime, end_utc: datetime, km: float) -> tuple[Span, ...]:
        """The parts of a stop at `km`, from `start_utc` to `end_utc`, when the pack is unsealed."""
        start, end = _utc(start_utc), _utc(end_utc)
        tz = self.clock(km)
        spans = []
        day = start.astimezone(tz).date()
        while day <= end.astimezone(tz).date():
            for a, b in self.unsealed:
                lo, hi = max(start, _utc_at(day, a, tz)), min(end, _utc_at(day, b, tz))
                if lo < hi:
                    spans.append((lo, hi))
            day += timedelta(days=1)
        return tuple(spans)

    def next_event(self, t_utc: datetime, km: float, stops_done: int = 0) -> Event:
        """What happens next for a car at `km` at `t_utc` that has served `stops_done` control stops.

        Call it when the car gets somewhere (`t_utc`: when it stopped driving) or when an event ends.
        A car at the km of a control stop it has not served is at that control stop.
        """
        t = _utc(t_utc)
        if not 0 <= stops_done <= len(self.stops):
            raise ValueError(f"stops_done must be 0..{len(self.stops)}")
        if not km >= self.start.km - KM_TOLERANCE:  # also refuses NaN
            raise ValueError(f"km must be a number from the start (km {self.start.km:g}) on")
        ahead = self.stops[stops_done] if stops_done < len(self.stops) else self.finish
        if km > ahead.km + KM_TOLERANCE:
            raise ValueError(f"car at km {km:g} has passed {ahead.name} (km {ahead.km:g}) without stopping")
        if km >= ahead.km - KM_TOLERANCE:
            if stops_done == len(self.stops):
                return Event(Kind.FINISH, t, t, place=ahead.name)
            return self._control_stop(t, km, ahead)

        opens, closes, penalty = self._window(t, km)
        if opens <= t:
            border = self._border_ahead(km)
            if border is not None and border.km < ahead.km:
                ahead = border
            return Event(
                Kind.DRIVE,
                t,
                closes,
                place=ahead.name,
                until_km=ahead.km,
                allowance_until_utc=closes + self.allowance,
            )
        end = opens + penalty
        return Event(Kind.NIGHT, t, end, charging=self.charging(t, end, km), penalty=penalty)

    def _clocks(self, km: float) -> list[ZoneInfo]:
        """The local clocks that must allow driving at `km`: the one there and, at a border, the next."""
        for here, there in pairwise(self.zones):
            if km < here.until_km - KM_TOLERANCE:
                return [here.tz]
            if km <= here.until_km + KM_TOLERANCE:
                return [here.tz, there.tz]
        return [self.zones[-1].tz]

    def _border_ahead(self, km: float) -> Place | None:
        """The next border after `km` where the local clock changes, or None."""
        for here, there in pairwise(self.zones):
            if km < here.until_km - KM_TOLERANCE:
                return Place(f"{there.region} border", here.until_km)
        return None

    def _day(self, t: datetime, clocks: list[ZoneInfo], days: int = 0) -> tuple[datetime, datetime]:
        """(opens, closes) of the driving window all `clocks` allow, on the local day of `t` plus `days`."""
        day = t.astimezone(clocks[0]).date() + timedelta(days=days)
        opens = max(_utc_at(day, self.drive_from, tz) for tz in clocks)
        closes = min(_utc_at(day, self.drive_until, tz) for tz in clocks)
        return opens, closes

    def _window(self, t: datetime, km: float) -> tuple[datetime, datetime, timedelta]:
        """When the car at `km` may drive (opens, closes) on the day of `t`, or on the next day once that
        window has closed, and the penalty for driving past it."""
        clocks = self._clocks(km)
        opens, closes = self._day(t, clocks)
        if t < closes:
            return opens, closes, timedelta(0)
        drove_until = self._day(t, clocks[:1])[1]  # the window closed on the clock the car drove in
        opens, closes = self._day(t, clocks, days=1)
        return opens, closes, self.overtime_penalty(t - drove_until)

    def _control_stop(self, t: datetime, km: float, stop: Place) -> Event:
        """Stop time counts inside the driving window only: timing pauses overnight."""
        opens, closes, penalty = self._window(t, km)
        now = max(t, opens + penalty)
        left = self.stop_duration
        while now + left > closes:  # runs past the window's end: the rest the next morning
            left -= max(closes - now, timedelta(0))
            now, closes = self._day(closes, self._clocks(km), days=1)
        end = now + left
        return Event(
            Kind.CONTROL_STOP, t, end, place=stop.name, charging=self.charging(t, end, km), penalty=penalty
        )


def load_rules(
    config: Path = RACE_CONFIG, control_stops: Path = CONTROL_STOPS, finish_km: float | None = None
) -> RaceRules:
    """The race rules, with each control stop at its route km when control_stops.parquet exists (the
    model uses route km, docs/data-contracts.md), otherwise at its official km.

    With route km, pass the route's length as `finish_km` (the last segment's `km_end`).
    """
    race = yaml.safe_load(config.read_text(encoding="utf-8"))
    stops_km = None
    if control_stops.exists():
        table = pd.read_parquet(control_stops, columns=["name", "route_km"])
        stops_km = dict(zip(table["name"], table["route_km"].astype(float), strict=True))
    return RaceRules.from_config(race, stops_km, finish_km)


def _clock(text: str) -> time:
    """A local clock time from the config, "HH:MM"."""
    return time.fromisoformat(str(text))


def _utc(t: datetime) -> datetime:
    if t.utcoffset() is None:
        raise ValueError("times must be timezone-aware (UTC)")
    return t.astimezone(UTC)


def _utc_at(day: date, local: time, tz: ZoneInfo) -> datetime:
    """Local clock time `local` on `day` in `tz`, as UTC."""
    return datetime.combine(day, local, tzinfo=tz).astimezone(UTC)


def _merge(spans: list[tuple[time, time]]) -> tuple[tuple[time, time], ...]:
    """Sorted, with overlapping or touching spans joined: 06:15–08:00 and 08:00–17:00 give 06:15–17:00."""
    merged: list[tuple[time, time]] = []
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return tuple(merged)
