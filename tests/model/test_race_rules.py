import copy
from datetime import UTC, date, datetime, time, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest
import yaml

from solar_race_planner.model.race_rules import Kind, RaceRules, load_rules

CONFIG_FILE = Path(__file__).parents[2] / "configs" / "race.bwsc.yaml"
RACE = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))
DAY_1 = date(2027, 8, 22)  # the 2027 start in Darwin (docs/bwsc-facts.md §6)
ACST = timezone(timedelta(hours=9, minutes=30))  # the local clock on the whole route in August


def at(day: int, clock: str) -> datetime:
    """Local clock time on race day `day` (1 = the start), as UTC."""
    local_day = DAY_1 + timedelta(days=day - 1)
    return datetime.combine(local_day, time.fromisoformat(clock), tzinfo=ACST).astimezone(UTC)


def minutes(n: float) -> timedelta:
    return timedelta(minutes=n)


@pytest.fixture(scope="module")
def rules() -> RaceRules:
    return RaceRules.from_config(RACE)  # official km: the tests read no data files


def test_the_race_starts_at_eight_local_time(rules):
    assert rules.race_start_utc(DAY_1) == datetime(2027, 8, 21, 22, 30, tzinfo=UTC)


def test_drives_until_the_window_closes_or_the_next_control_stop(rules):
    drive = rules.next_event(at(1, "10:00"), 100.0)
    assert drive.kind == Kind.DRIVE
    assert drive.end_utc == at(1, "17:00")
    assert (drive.place, drive.until_km) == ("Katherine", 322.0)
    assert drive.allowance_until_utc == at(1, "17:10")


def test_a_control_stop_takes_thirty_minutes_and_the_array_charges(rules):
    stop = rules.next_event(at(1, "11:00"), 322.0)
    assert (stop.kind, stop.place) == (Kind.CONTROL_STOP, "Katherine")
    assert stop.end_utc == at(1, "11:30")
    assert stop.charging == ((at(1, "11:00"), at(1, "11:30")),)

    drive = rules.next_event(stop.end_utc, 322.0, stops_done=1)
    assert (drive.kind, drive.place) == (Kind.DRIVE, "Dunmarra")


def test_a_control_stop_late_in_the_day_ends_the_next_morning(rules):
    # 10 minutes before 17:00 and the other 20 from 08:00; the array charges until the pack is
    # sealed at 19:15 and again from 06:15.
    stop = rules.next_event(at(1, "16:50"), 322.0)
    assert stop.end_utc == at(2, "08:20")
    assert stop.penalty == timedelta(0)
    assert stop.charging == ((at(1, "16:50"), at(1, "19:15")), (at(2, "06:15"), at(2, "08:20")))


def test_the_car_stops_where_it_is_at_the_end_of_the_day(rules):
    night = rules.next_event(at(1, "17:00"), 500.0, stops_done=1)
    assert night.kind == Kind.NIGHT
    assert night.end_utc == at(2, "08:00")
    assert night.charging == ((at(1, "17:00"), at(1, "19:15")), (at(2, "06:15"), at(2, "08:00")))


@pytest.mark.parametrize(("stopped", "penalty_min"), [("17:06", 6), ("17:10", 10), ("17:15", 20)])
def test_driving_past_the_window_delays_the_next_start(rules, stopped, penalty_min):
    # Up to 10 minutes late: 1 minute per minute; after that, 2 per minute (17:15: 10 + 2 x 5).
    night = rules.next_event(at(1, stopped), 500.0, stops_done=1)
    assert night.penalty == minutes(penalty_min)
    assert night.end_utc == at(2, "08:00") + minutes(penalty_min)


def test_a_control_stop_reached_late_is_served_after_the_penalty(rules):
    stop = rules.next_event(at(1, "17:04"), 322.0)
    assert stop.penalty == minutes(4)
    assert stop.end_utc == at(2, "08:34")


def test_waits_for_the_window_in_the_morning(rules):
    night = rules.next_event(at(2, "06:00"), 500.0, stops_done=1)
    assert night.kind == Kind.NIGHT
    assert night.end_utc == at(2, "08:00")
    assert night.charging == ((at(2, "06:15"), at(2, "08:00")),)


def test_after_the_last_control_stop_the_car_drives_to_the_finish(rules):
    drive = rules.next_event(at(5, "10:00"), 2800.0, stops_done=9)
    assert (drive.kind, drive.place, drive.until_km) == (Kind.DRIVE, "Adelaide (Victoria Park)", 3026.92)
    assert rules.next_event(at(5, "13:00"), 3026.92, stops_done=9).kind == Kind.FINISH


def test_rejects_a_car_past_a_control_stop_it_has_not_served(rules):
    with pytest.raises(ValueError, match="Katherine"):
        rules.next_event(at(1, "12:00"), 330.0)


def test_rejects_times_without_a_timezone(rules):
    with pytest.raises(ValueError, match="timezone"):
        rules.next_event(datetime(2027, 8, 22, 10, 0), 100.0)


def test_south_australia_moves_its_clock_in_october(rules):
    # The window closes at 17:00 local. In August that is UTC+9:30 on both sides of the border;
    # from the first Sunday in October, South Australia is on UTC+10:30.
    august = datetime(2027, 8, 23, 1, 0, tzinfo=UTC)
    october = datetime(2027, 10, 11, 1, 0, tzinfo=UTC)
    nt = (1000.0, 3)  # (km, stops served): between Tennant Creek and Barrow Creek
    sa = (2500.0, 8)  # between Glendambo and Port Augusta
    assert rules.next_event(august, *nt).end_utc == datetime(2027, 8, 23, 7, 30, tzinfo=UTC)
    assert rules.next_event(august, *sa).end_utc == datetime(2027, 8, 23, 7, 30, tzinfo=UTC)
    assert rules.next_event(october, *nt).end_utc == datetime(2027, 10, 11, 7, 30, tzinfo=UTC)
    assert rules.next_event(october, *sa).end_utc == datetime(2027, 10, 11, 6, 30, tzinfo=UTC)


def test_the_car_stops_at_the_border_where_the_clock_changes(rules):
    # October: South Australia is an hour ahead. A car that reaches the border at 16:30 NT time
    # (17:30 SA) stays on the NT side for the night, without a penalty: it never drove late.
    sa = timezone(timedelta(hours=10, minutes=30))
    drive = rules.next_event(datetime(2027, 10, 12, 15, 0, tzinfo=ACST), 1750.0, stops_done=6)
    assert (drive.until_km, drive.place) == (1788.0, "South Australia border")
    assert drive.end_utc == datetime(2027, 10, 12, 17, 0, tzinfo=ACST)

    night = rules.next_event(datetime(2027, 10, 12, 16, 30, tzinfo=ACST), 1788.0, stops_done=6)
    assert (night.kind, night.penalty) == (Kind.NIGHT, timedelta(0))
    assert night.end_utc == datetime(2027, 10, 13, 8, 0, tzinfo=ACST)

    morning = rules.next_event(night.end_utc, 1788.0, stops_done=6)
    assert (morning.kind, morning.place) == (Kind.DRIVE, "Coober Pedy")
    assert morning.end_utc == datetime(2027, 10, 13, 17, 0, tzinfo=sa)

    # In August both sides are on the same clock: the car drives on.
    august = rules.next_event(datetime(2027, 8, 24, 16, 30, tzinfo=ACST), 1788.0, stops_done=6)
    assert (august.kind, august.end_utc) == (Kind.DRIVE, datetime(2027, 8, 24, 17, 0, tzinfo=ACST))


def test_every_rule_comes_from_the_config():
    race = copy.deepcopy(RACE)
    race["driving_window"] = ["09:00", "16:00"]
    race["control_stop_minutes"] = 15
    race["end_of_day"] = {"allowance_minutes": 5, "penalty_within": 1, "penalty_beyond": 3}
    race["static_charging_windows"] = [["06:30", "07:30"], ["17:30", "18:30"]]
    rules = RaceRules.from_config(race)

    assert rules.next_event(at(1, "10:00"), 100.0).end_utc == at(1, "16:00")
    assert rules.next_event(at(1, "10:00"), 322.0).end_utc == at(1, "10:15")
    night = rules.next_event(at(1, "16:07"), 500.0, stops_done=1)
    assert night.penalty == minutes(5 + 3 * 2)
    assert night.end_utc == at(2, "09:11")
    # Charging in the two windows, and in the driving window while the car waits out its penalty.
    assert night.charging == (
        (at(1, "17:30"), at(1, "18:30")),
        (at(2, "06:30"), at(2, "07:30")),
        (at(2, "09:00"), at(2, "09:11")),
    )


def changed(**keys) -> dict:
    race = copy.deepcopy(RACE)
    race.update(keys)
    return race


@pytest.mark.parametrize(
    "race",
    [
        changed(driving_window=["17:00", "08:00"]),
        changed(static_charging_windows=[["19:15", "06:15"]]),
        changed(control_stops=[{"name": "B", "km": 600}, {"name": "A", "km": 300}]),
        changed(control_stops=[{"name": "A", "km": 3100}]),
        changed(clock=[{"region": "North", "until_km": 1788, "timezone": "Australia/Darwin"}]),
    ],
    ids=["window backwards", "charging over midnight", "stops out of order", "stop after finish", "no clock"],
)
def test_rejects_a_config_that_makes_no_sense(race):
    with pytest.raises(ValueError):
        RaceRules.from_config(race)


def test_control_stops_at_their_route_km_once_the_route_is_built(tmp_path):
    # The control-stop file places each stop on the route and the model uses that km; without the
    # file, the official km.
    names = [s["name"] for s in RACE["control_stops"]]
    official = [float(s["km"]) for s in RACE["control_stops"]]
    stops_file = tmp_path / "control_stops.parquet"
    table = pd.DataFrame({"name": names, "official_km": official, "route_km": [km + 2.5 for km in official]})
    table.to_parquet(stops_file)

    built = load_rules(CONFIG_FILE, stops_file, finish_km=3030.0)
    assert built.stops[0].km == 324.5
    assert built.finish.km == 3030.0
    assert load_rules(CONFIG_FILE, tmp_path / "missing.parquet").stops[0].km == 322.0


def test_a_whole_race_at_constant_speed(rules):
    # What the simulator will do: drive, ask what happens next, repeat until the finish.
    speed_kmh = 80.0
    t, km, done = rules.race_start_utc(DAY_1), 0.0, 0
    events = []
    for _ in range(100):  # a few dozen events; more means the loop is stuck
        event = rules.next_event(t, km, done)
        events.append(event)
        if event.kind == Kind.FINISH:
            break
        if event.kind == Kind.DRIVE:
            to_place = timedelta(hours=(event.until_km - km) / speed_kmh)
            if t + to_place <= event.end_utc:
                t, km = t + to_place, event.until_km
            else:  # the window closes first: stop where the car is
                km += (event.end_utc - t) / timedelta(hours=1) * speed_kmh
                t = event.end_utc
        else:
            if event.kind == Kind.CONTROL_STOP:
                done += 1
            t = event.end_utc

    drives = [e for e in events if e.kind == Kind.DRIVE]
    nights = [e for e in events if e.kind == Kind.NIGHT]
    served = [e.place for e in events if e.kind == Kind.CONTROL_STOP]
    assert events[-1].kind == Kind.FINISH
    assert served == [s["name"] for s in RACE["control_stops"]]
    assert all(e.penalty == timedelta(0) for e in events)  # a car that keeps to the events is never late
    assert all(time(8, 0) <= e.start_utc.astimezone(ACST).time() < time(17, 0) for e in drives)
    assert [e.start_utc.astimezone(ACST).time() for e in nights] == [time(17, 0)] * 4
    # 37.8 h of driving and 9 x 30 min of stops, in 9-hour days: the 5th day, at about 14:20.
    assert abs(events[-1].start_utc - at(5, "14:20")) < minutes(1)
