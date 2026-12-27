"""Each room's weekday, weekend and holiday schedules, and the boiler's schedule.

A room's day is a list of heating periods; outside them its background
temperature applies. Hive instead stores, for each day of the week, the times at
which the target changes. This module converts between the two, and works out the
main thermostat's schedule from the rooms'. No Hive calls and no Streamlit here.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DAYS = (
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
)  # fmt: skip
WEEKEND = ("saturday", "sunday")
KINDS = ("weekday", "weekend", "holiday")
MIDNIGHT = 24 * 60
ALL = "all"  # the id of the plan that is copied to every room
MAX_CHANGES = 6  # changes per day that Hive's own schedules use
DEFAULT_BACKGROUND = 7.0

HiveWeek = dict[str, list[dict[str, Any]]]


class ScheduleError(ValueError):
    """A schedule the user needs to correct."""


@dataclass(frozen=True, order=True)
class Period:
    """Heat to `celsius` from `start` to `end`, in minutes after midnight."""

    start: int
    end: int
    celsius: float


@dataclass
class Plan:
    """The schedules for one room, or for "All"."""

    weekday: list[Period] = field(default_factory=list)
    weekend: list[Period] = field(default_factory=list)
    holiday: list[Period] = field(default_factory=list)
    background: float = DEFAULT_BACKGROUND
    holiday_on: bool = False

    def hive_week(self) -> HiveWeek:
        """The schedule Hive should have now, given the holiday switch."""
        return self._week(self.holiday_on)

    def same_periods(self, other: Plan) -> bool:
        """Whether both have the same schedules, whatever the holiday switch."""
        return self.background == other.background and all(
            sorted(getattr(self, k)) == sorted(getattr(other, k)) for k in KINDS
        )

    def validate(self) -> None:
        """Raise ScheduleError unless every schedule can be sent to Hive."""
        for kind in KINDS:
            _check_periods(kind, getattr(self, kind))
        self._week(False)
        self._week(True)

    def _week(self, holiday: bool) -> HiveWeek:
        kinds = {
            day: "holiday" if holiday else "weekend" if day in WEEKEND else "weekday"
            for day in DAYS
        }
        week = {}
        for i, day in enumerate(DAYS):
            # Hive carries the last target over midnight into the next day.
            previous = getattr(self, kinds[DAYS[i - 1]])
            carries_over = any(p.end == MIDNIGHT for p in previous)
            week[day] = _day_changes(
                kinds[day], getattr(self, kinds[day]), self.background, carries_over
            )
        return week


# ----------------------------------------------------------------- conversion


def format_time(minutes: int) -> str:
    return f"{minutes // 60 % 24:02d}:{minutes % 60:02d}"


def _check_periods(kind: str, periods: list[Period]) -> None:
    label = kind.capitalize()
    ordered = sorted(periods)
    for p in ordered:
        if not 0 <= p.start < p.end <= MIDNIGHT:
            raise ScheduleError(
                f"{label}: the period starting {format_time(p.start)} must end later "
                "the same day. To heat past midnight, end it at 00:00 and add "
                "another period starting at 00:00."
            )
    for first, second in zip(ordered, ordered[1:]):
        if second.start < first.end:
            raise ScheduleError(
                f"{label}: the periods starting {format_time(first.start)} and "
                f"{format_time(second.start)} overlap."
            )


def _day_changes(
    kind: str, periods: list[Period], background: float, carries_over: bool
) -> list[dict[str, Any]]:
    changes: dict[int, float] = {}
    if carries_over or not periods:
        changes[0] = background
    for p in sorted(periods):
        changes[p.start] = p.celsius  # replaces the previous end if they touch
        if p.end < MIDNIGHT:
            changes[p.end] = background
    if len(changes) > MAX_CHANGES:
        raise ScheduleError(
            f"{kind.capitalize()}: too many periods. Hive allows {MAX_CHANGES} "
            "temperature changes a day, which is 3 separate periods."
        )
    return [_slot(start, celsius) for start, celsius in sorted(changes.items())]


def _slot(start: int, celsius: float) -> dict[str, Any]:
    return {"start": start, "value": {"target": celsius}}


def day_periods(week: HiveWeek) -> dict[str, list[Period]]:
    """Each day as periods that fill it from 00:00 to midnight.

    Raises ScheduleError if Hive's data is missing or not as expected.
    """
    try:
        slots = {
            day: sorted((s["start"], float(s["value"]["target"])) for s in week[day])
            for day in DAYS
        }
    except (KeyError, TypeError, ValueError) as err:
        raise ScheduleError("Hive's schedule could not be read.") from err
    changes = [change for day in DAYS for change in slots[day]]
    if not changes:
        raise ScheduleError("Hive's schedule is empty.")
    current = changes[-1][1]  # Sunday's last target carries into Monday
    days = {}
    for day in DAYS:
        if not slots[day] or slots[day][0][0] > 0:
            slots[day].insert(0, (0, current))
        ends = [start for start, _ in slots[day][1:]] + [MIDNIGHT]
        days[day] = _join(
            [Period(start, end, c) for (start, c), end in zip(slots[day], ends)]
        )
        current = slots[day][-1][1]
    return days


def _join(periods: list[Period]) -> list[Period]:
    """Merge neighbouring periods that have the same temperature."""
    joined: list[Period] = []
    for p in periods:
        if joined and joined[-1].celsius == p.celsius:
            joined[-1] = Period(joined[-1].start, p.end, p.celsius)
        else:
            joined.append(p)
    return joined


def same_week(a: HiveWeek | None, b: HiveWeek | None) -> bool:
    """Whether two schedules ask for the same temperatures all week."""
    try:
        return day_periods(a) == day_periods(b)
    except ScheduleError:
        return False


def plan_from_hive(week: HiveWeek | None) -> Plan:
    """A plan matching Hive's Monday and Saturday; empty if it can't be read."""
    try:
        days = day_periods(week)
    except ScheduleError:
        return Plan()
    background = min(p.celsius for p in days["monday"])
    weekday, weekend = (
        [p for p in days[day] if p.celsius != background]
        for day in ("monday", "saturday")
    )
    return Plan(weekday, weekend, list(weekend), background)


# --------------------------------------------------------------------- boiler


def boiler_week(rooms: list[HiveWeek], limit: int | None = MAX_CHANGES) -> HiveWeek:
    """The main thermostat's schedule: at any time, the highest room target.

    If a day needs more than `limit` changes, the least costly neighbouring
    periods are merged at the higher temperature. The boiler may then be on
    slightly longer than the rooms need, but never shorter.
    """
    days = [day_periods(week) for week in rooms]
    week = {day: _highest([room[day] for room in days]) for day in DAYS}
    while limit is not None:
        crowded = [day for day in DAYS if len(_changes(week, day)) > limit]
        if not crowded:
            break
        week[crowded[0]] = _merge_cheapest(week[crowded[0]])
    return {day: [_slot(p.start, p.celsius) for p in _changes(week, day)] for day in DAYS}


def _highest(rooms: list[list[Period]]) -> list[Period]:
    starts = sorted({p.start for room in rooms for p in room})
    return _join(
        [
            Period(
                start,
                end,
                max(p.celsius for room in rooms for p in room if p.start <= start < p.end),
            )
            for start, end in zip(starts, [*starts[1:], MIDNIGHT])
        ]
    )


def contributions(
    room: list[Period], highest: list[Period]
) -> list[tuple[Period, bool]]:
    """Split a room's day by whether it sets the main temperature.

    `highest` is the same day of boiler_week(..., limit=None). Each part is
    paired with True where the room asks for as much as any room does.
    """
    parts: list[tuple[Period, bool]] = []
    for p in room:
        for h in highest:
            start, end = max(p.start, h.start), min(p.end, h.end)
            if start >= end:
                continue
            leads = p.celsius >= h.celsius
            if parts and (parts[-1][0].celsius, parts[-1][1]) == (p.celsius, leads):
                parts[-1] = (Period(parts[-1][0].start, end, p.celsius), leads)
            else:
                parts.append((Period(start, end, p.celsius), leads))
    return parts


def _changes(week: dict[str, list[Period]], day: str) -> list[Period]:
    """The periods that need a change in Hive: not one carried over midnight."""
    periods = week[day]
    yesterday = week[DAYS[DAYS.index(day) - 1]]
    carried = len(periods) > 1 and yesterday[-1].celsius == periods[0].celsius
    return periods[1:] if carried else periods


def _merge_cheapest(periods: list[Period]) -> list[Period]:
    def extra_heat(i: int) -> float:
        a, b = periods[i], periods[i + 1]
        cooler = a if a.celsius < b.celsius else b
        return abs(a.celsius - b.celsius) * (cooler.end - cooler.start)

    i = min(range(len(periods) - 1), key=extra_heat)
    a, b = periods[i], periods[i + 1]
    merged = Period(a.start, b.end, max(a.celsius, b.celsius))
    return _join([*periods[:i], merged, *periods[i + 2 :]])


# -------------------------------------------------------------------- storage


class PlanStore:
    """Saves the plans in a JSON file, by room id or ALL. It holds no credentials."""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict[str, Plan]:
        """Plans by thermostat id, or ALL."""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        for item in raw.values():
            for kind in KINDS:
                item[kind] = [Period(**p) for p in item[kind]]
        return {thermostat_id: Plan(**item) for thermostat_id, item in raw.items()}

    def save(self, new: dict[str, Plan]) -> None:
        """Add or replace plans by id. If any is invalid, none is saved."""
        for plan in new.values():
            plan.validate()
        plans = self.load() | new
        text = json.dumps({i: asdict(p) for i, p in plans.items()}, indent=2)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, self.path)  # never leaves a half-written file
