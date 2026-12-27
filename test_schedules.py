"""Tests for turning heating periods into Hive's format, for the
boiler's schedule, and for saving plans."""

import pytest

from schedules import (
    DAYS,
    MIDNIGHT,
    Period,
    Plan,
    PlanStore,
    ScheduleError,
    boiler_week,
    contributions,
    day_periods,
    plan_from_hive,
    same_week,
)


def slots(day):
    return [(s["start"], s["value"]["target"]) for s in day]


def test_weekday_weekend_and_holiday_land_on_the_right_days():
    g = Plan(
        weekday=[Period(360, 480, 20)],
        weekend=[Period(540, 600, 21)],
        holiday=[Period(600, 660, 15)],
    )
    week = g.hive_week()
    assert list(week) == list(DAYS)
    assert all(slots(week[d]) == [(360, 20), (480, 7)] for d in DAYS[:5])
    assert all(slots(week[d]) == [(540, 21), (600, 7)] for d in DAYS[5:])
    g.holiday_on = True
    assert all(slots(d) == [(600, 15), (660, 7)] for d in g.hive_week().values())


def test_touching_periods_and_no_periods():
    week = Plan(weekday=[Period(480, 600, 18), Period(360, 480, 20)]).hive_week()
    assert slots(week["monday"]) == [(360, 20), (480, 18), (600, 7)]
    assert slots(week["saturday"]) == [(0, 7)]


def test_heat_until_midnight_stops_the_next_day():
    week = Plan(
        weekday=[Period(1200, MIDNIGHT, 20)], weekend=[Period(0, 60, 20)]
    ).hive_week()
    assert slots(week["tuesday"]) == [(0, 7), (1200, 20)]  # Monday's heat ends
    assert slots(week["saturday"]) == [(0, 20), (60, 7)]  # Friday's carries on
    assert slots(week["monday"]) == [(1200, 20)]


@pytest.mark.parametrize(
    "periods, message",
    [
        ([Period(480, 360, 20)], "must end later"),
        ([Period(480, 480, 20)], "must end later"),
        ([Period(360, 480, 20), Period(450, 600, 20)], "overlap"),
        ([Period(h * 60, h * 60 + 30, 20) for h in (6, 9, 12, 15)], "too many"),
    ],
)
def test_bad_periods(periods, message):
    with pytest.raises(ScheduleError, match=message):
        Plan(holiday=periods).validate()


def week(*changes, weekend=None):
    def day(pairs):
        return [{"start": int(h * 60), "value": {"target": c}} for h, c in pairs]

    return {d: day(weekend if weekend and d in DAYS[5:] else changes) for d in DAYS}


def test_existing_hive_schedule_survives_a_round_trip():
    hive = week((5.5, 20), (8.5, 7), (12, 12), (14, 7), (16, 20), (18, 7))
    plan = plan_from_hive(hive)
    assert plan.background == 7
    assert plan.weekday == [
        Period(330, 510, 20), Period(720, 840, 12), Period(960, 1080, 20)
    ]  # fmt: skip
    assert same_week(plan.hive_week(), hive)
    plan.validate()


@pytest.mark.parametrize(
    "bad", [None, {}, {"monday": []}, {"monday": [{"start": 0}]}, {d: [] for d in DAYS}]
)
def test_unusable_hive_schedule_gives_an_empty_plan(bad):
    assert plan_from_hive(bad) == Plan()
    assert not same_week(bad, bad)


def test_same_week_ignores_changes_that_change_nothing():
    assert same_week(week((6, 20), (8, 7)), week((0, 7), (6, 20.0), (7, 20), (8, 7)))
    assert not same_week(week((6, 20), (8, 7)), week((6, 20), (9, 7)))


def test_store(tmp_path):
    store = PlanStore(tmp_path / "plans.json")
    assert store.load() == {}
    a, b = Plan(weekday=[Period(360, 480, 20.5)]), Plan(holiday_on=True)
    store.save({"a": a})
    store.save({"b": b})
    assert store.load() == {"a": a, "b": b}
    with pytest.raises(ScheduleError):
        store.save({"b": a, "a": Plan(weekend=[Period(480, 360, 20)])})
    assert store.load() == {"a": a, "b": b}


# ---- boiler


def assert_covers(boiler, rooms):
    """At every quarter hour of the week, no room asks for more than the boiler."""

    def at(periods, minute):
        return next(p.celsius for p in periods if p.start <= minute < p.end)

    boiler, rooms = day_periods(boiler), [day_periods(r) for r in rooms]
    for day in DAYS:
        for minute in range(0, MIDNIGHT, 15):
            assert at(boiler[day], minute) >= max(at(r[day], minute) for r in rooms)


def test_boiler_is_on_whenever_any_room_is():
    rooms = [week((6, 20), (8, 7)), week((7, 18), (9, 7)), week((17, 19), (18, 7))]
    boiler = boiler_week(rooms)
    assert slots(boiler["monday"]) == [
        (360, 20), (480, 18), (540, 7), (1020, 19), (1080, 7)
    ]  # fmt: skip
    assert_covers(boiler, rooms)


def test_contributions_show_who_sets_the_temperature():
    early, late = week((6, 20), (8, 7)), week((7, 18), (9, 7))
    highest = day_periods(boiler_week([early, late], limit=None))["monday"]
    assert contributions(day_periods(early)["monday"], highest) == [
        (Period(0, 360, 7), True),
        (Period(360, 480, 20), True),
        (Period(480, 540, 7), False),
        (Period(540, MIDNIGHT, 7), True),
    ]
    assert contributions(day_periods(late)["monday"], highest)[1:4] == [
        (Period(360, 420, 7), False),
        (Period(420, 480, 18), False),
        (Period(480, 540, 18), True),
    ]


def test_boiler_with_one_room_matches_it():
    room = week((6, 20), (8, 7))
    assert same_week(boiler_week([room]), room)


def test_boiler_covers_heat_carried_over_midnight():
    rooms = [week((2, 7), (22, 20)), week((6, 18), (8, 7))]
    boiler = boiler_week(rooms)
    assert_covers(boiler, rooms)
    assert day_periods(boiler)["monday"][0] == Period(0, 120, 20)


def test_boiler_with_too_many_changes_heats_more_never_less():
    # Shaped like a real home: seven different changes on a weekday.
    rooms = [
        week((5.5, 20), (8.5, 7), (12, 12), (14, 7), (16, 20), (18, 7)),
        week((6, 20), (8, 10), (13, 19), (13.5, 10), (16, 19), (17.5, 7),
             weekend=[(6, 20), (8, 7), (13, 19), (14, 7), (17.5, 19), (19, 7)]),
        week((5.5, 19), (8.5, 7), (12, 19), (13.5, 7), (16, 19), (18, 7)),
    ]  # fmt: skip
    exact = boiler_week(rooms, limit=None)
    assert max(map(len, exact.values())) > 6
    boiler = boiler_week(rooms)
    assert max(map(len, boiler.values())) <= 6
    assert_covers(boiler, rooms)


def test_boiler_covers_random_rooms():
    import random

    rng = random.Random(1)
    for _ in range(40):
        rooms = []
        for _ in range(6):
            room = {}
            for day in DAYS:
                starts = sorted(rng.sample(range(0, MIDNIGHT, 15), rng.randint(1, 6)))
                room[day] = [
                    {"start": s, "value": {"target": rng.choice([7, 12, 18, 20.5])}}
                    for s in starts
                ]
            rooms.append(room)
        boiler = boiler_week(rooms)
        assert max(map(len, boiler.values())) <= 6
        assert_covers(boiler, rooms)
