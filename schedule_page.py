"""The Schedules screen: edit and save each room's schedule.

Saving only stores it in this app. send_all() sends everything to Hive.

"All" is not a real thermostat: saving it copies its schedules to every room, and
each room can then be changed on its own.

The main thermostat controls the boiler, so its schedule is worked out from the
rooms' and can only be viewed.
"""

import html
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import time as clock
from pathlib import Path

import streamlit as st

from hive_client import (
    TEMPERATURE_STEP,
    HiveClient,
    HiveConnectionError,
    HiveError,
    HiveReauthRequired,
    Mode,
    Thermostat,
)
from schedules import (
    ALL,
    DAYS,
    KINDS,
    MIDNIGHT,
    HiveWeek,
    Period,
    Plan,
    PlanStore,
    ScheduleError,
    boiler_week,
    contributions,
    day_periods,
    format_time,
    plan_from_hive,
    same_week,
)

SETTLE_S = 1
LOW, HIGH = 5.0, 32.0
MIN_GAP = 45  # minutes needed between two periods to offer adding one there
KIND_LABELS = {
    "weekday": "Weekday (Mon–Fri)",
    "weekend": "Weekend (Sat–Sun)",
    "holiday": "Holiday",
}
STORE = PlanStore(Path(__file__).with_name("plans.json"))

state = st.session_state


# ---------------------------------------------------------------------- draft
# Edits live in a draft until saved. Each row has its own id, so its controls
# keep their values when other rows are added or removed.


def _row(period: Period) -> dict:
    state.row_count = state.get("row_count", 0) + 1
    return {
        "id": state.row_count,
        "start": clock(*divmod(period.start, 60)),
        "end": clock(*divmod(period.end % MIDNIGHT, 60)),
        "celsius": float(period.celsius),
    }


def _draft(item_id: str, plan: Plan) -> dict:
    drafts = state.setdefault("drafts", {})
    if item_id not in drafts:
        drafts[item_id] = {
            "background": float(plan.background),
            **{k: [_row(p) for p in getattr(plan, k)] for k in KINDS},
        }
        state.pop(f"background-{item_id}", None)
    return drafts[item_id]


def _periods(rows: list[dict]) -> list[Period]:
    def minutes(value: clock) -> int:
        return value.hour * 60 + value.minute

    # An end of 00:00 means midnight at the end of the day.
    return sorted(
        Period(minutes(r["start"]), minutes(r["end"]) or MIDNIGHT, r["celsius"])
        for r in rows
    )


def _last_end(rows: list[dict]) -> int:
    return max((p.end for p in _periods(rows)), default=6 * 60)


def _add_row(rows: list[dict]) -> None:
    """Add a period an hour after the last one, or sooner if the day is nearly over."""
    last_end = _last_end(rows)
    if rows and MIN_GAP <= MIDNIGHT - last_end < 120:
        _insert_row(rows, len(rows), (last_end, MIDNIGHT))
        return
    start = min(last_end + (60 if rows else 0), MIDNIGHT - 60)
    celsius = rows[-1]["celsius"] if rows else 20.0
    rows.append(_row(Period(start, min(start + 120, MIDNIGHT), celsius)))


def _insert_row(rows: list[dict], index: int, gap: tuple[int, int]) -> None:
    """Add a period at rows[index], centred in this gap.

    It lasts up to 2 hours, and at most a third of the gap, in steps of 15 minutes.
    """
    length = max(15, min(120, (gap[1] - gap[0]) // 3 // 15 * 15))
    start = (sum(gap) - length) // 2 // 15 * 15
    celsius = rows[max(index - 1, 0)]["celsius"]  # the one before, if any
    period = Period(start, start + length, celsius)
    rows.insert(index, _row(period))


def _remove_row(rows: list[dict], row_id: int) -> None:
    rows[:] = [r for r in rows if r["id"] != row_id]


# ------------------------------------------------------------- sending to Hive


def _split(thermostats: list[Thermostat]) -> tuple[list[Thermostat], list[Thermostat]]:
    """Separate the main (boiler) thermostats from the rooms."""
    boilers = [t for t in thermostats if t.is_main]
    return boilers, [t for t in thermostats if not t.is_main]


def _room_weeks(
    rooms: list[Thermostat], plans: dict[str, Plan], sent: bool
) -> list[HiveWeek]:
    """Each room's week, in the same order.

    With `sent`, that is what it will be once every saved plan is in Hive. Without,
    it is what the boiler must cover until then: the schedule in Hive combined with
    any saved plan.
    """
    weeks = []
    for room in rooms:
        try:
            day_periods(room.schedule)
        except ScheduleError as err:
            raise HiveError(f"{room.name}: {err}") from err
        both = [room.schedule]
        if room.id in plans:
            both = [plans[room.id].hive_week()] + ([] if sent else both)
        weeks.append(boiler_week(both, limit=None))
    return weeks


def unsent(thermostats: list[Thermostat]) -> list[str]:
    """Names of the thermostats whose schedule in Hive is not as it should be."""
    plans = STORE.load()
    boilers, rooms = _split(thermostats)
    names = [
        r.name
        for r in rooms
        if r.id in plans and not same_week(r.schedule, plans[r.id].hive_week())
    ]
    try:
        week = boiler_week(_room_weeks(rooms, plans, sent=True)) if rooms else None
    except HiveError:
        week = None  # can't be worked out; the main thermostat's page says why
    if week:
        names += [b.name for b in boilers if not same_week(b.schedule, week)]
    return names


def _update_boilers(
    client: HiveClient, thermostats: list[Thermostat], plans: dict[str, Plan]
) -> bool:
    """Make each main thermostat cover the rooms. True if anything changed."""
    boilers, rooms = _split(thermostats)
    if not rooms:
        return False
    week, changed = boiler_week(_room_weeks(rooms, plans, sent=False)), False
    for boiler in boilers:
        if not same_week(boiler.schedule, week):
            client.set_schedule(boiler, week)
            changed = True
    return changed


def send_all(client: HiveClient) -> None:
    """Send every saved plan that Hive does not have, and update the boiler.

    The boiler is widened before the rooms change and trimmed afterwards. If any
    step fails, the boiler still covers whatever the rooms are doing. One room
    failing, for example because it is offline, does not stop the others.
    """
    state.pop("schedule_problem", None)
    plans, problems = STORE.load(), []
    try:
        thermostats = client.thermostats()
        changed = _update_boilers(client, thermostats, plans)
        for room in _split(thermostats)[1]:
            if room.id not in plans:
                continue
            week = plans[room.id].hive_week()
            if same_week(room.schedule, week):
                continue
            try:
                client.set_schedule(room, week)
                changed = True
            except (HiveReauthRequired, HiveConnectionError):
                raise  # the other rooms would fail too
            except HiveError as err:
                problems.append(str(err))
        if changed:
            time.sleep(SETTLE_S)
            _update_boilers(client, client.thermostats(), plans)
            if not problems:
                state.toast = "Sent to Hive"
    except HiveReauthRequired:
        pass  # the sign-in form appears on this same rerun
    except HiveError as err:
        problems.append(str(err))
    if problems:
        state.schedule_problem = " ".join(problems)
    state.pop("fetched_at", None)  # reload, so the status shown is Hive's own


def _save(new: dict[str, Plan]) -> bool:
    """Save plans by id. Nothing goes to Hive until send_all()."""
    state.pop("schedule_error", None)
    try:
        STORE.save(new)
    except ScheduleError as err:
        state.schedule_error = str(err)
        return False
    return True


def _current_plan(room: Thermostat, plans: dict[str, Plan]) -> Plan:
    return plans.get(room.id) or plan_from_hive(room.schedule)


def _drafted(item_id: str, holiday_on: bool) -> Plan:
    draft = state.drafts[item_id]
    return Plan(
        **{kind: _periods(draft[kind]) for kind in KINDS},
        background=draft["background"],
        holiday_on=holiday_on,
    )


def _save_draft(room: Thermostat, holiday_on: bool) -> None:
    if _save({room.id: _drafted(room.id, holiday_on)}):
        del state.drafts[room.id]


def _discard_draft(item_id: str) -> None:
    """Drop unsaved edits, so the editor shows the saved schedules again."""
    state.drafts.pop(item_id, None)
    state.pop("schedule_error", None)


def _save_all_draft(rooms: list[Thermostat]) -> None:
    """Copy the "All" schedules to every room, keeping each holiday switch."""
    plans = STORE.load()
    new = {r.id: _drafted(ALL, _current_plan(r, plans).holiday_on) for r in rooms}
    if _save({ALL: _drafted(ALL, False)} | new):
        state.drafts.clear()  # unsaved edits to single rooms are replaced too


def _switch_holiday(rooms: list[Thermostat], key: str) -> None:
    """Switch these rooms, each to its own holiday periods."""
    plans = STORE.load()
    _save({r.id: replace(_current_plan(r, plans), holiday_on=state[key]) for r in rooms})


# -------------------------------------------------------------------- display


HEATING = "background:#c2410c;color:#fff"
SUPPORTING = "background:#fdba74;color:#431407"
IDLE = "opacity:.75"
HOURS = (
    '<div style="display:flex;justify-content:space-between;font-size:11px;'
    'opacity:.7">'
    + "".join(f"<span>{h:02d}:00</span>" for h in (0, 6, 12, 18, 24))
    + "</div>"
)


def _bar(blocks: list[tuple[Period, str, str]], height: int = 28) -> str:
    """HTML for a 24-hour bar. Each block is a period, its style and a tooltip.

    Every block shows its temperature; short ones use smaller text to fit.
    """
    inner = "".join(
        f'<div title="{html.escape(tip)}" style="position:absolute;'
        f"left:{p.start / MIDNIGHT:.2%};"
        f"width:{(p.end - p.start) / MIDNIGHT:.2%};height:100%;{style};"
        f"border-radius:4px;font-size:{12 if p.end - p.start > 30 else 9}px;"
        f"line-height:{height}px;display:flex;justify-content:center;"
        f'white-space:nowrap">{p.celsius:g}°</div>'
        for p, style, tip in blocks
        if p.end > p.start
    )
    return (
        f'<div style="position:relative;height:{height}px;border-radius:4px;'
        f'background:rgba(128,128,128,.2)">{inner}</div>'
    )


def _show_bars(content: str) -> None:
    """Show bars, scrolling sideways where the labels would not fit."""
    st.html(
        f'<div style="overflow-x:auto"><div style="min-width:700px">{content}'
        "</div></div>"
    )


def _times(p: Period) -> str:
    return f"{format_time(p.start)}–{format_time(p.end)}"


def _timeline(periods: list[Period], background: float) -> None:
    """A 24-hour bar with the heating periods marked."""
    blocks, reached = [(p, HEATING, _times(p)) for p in periods], 0
    for p in [*periods, Period(MIDNIGHT, MIDNIGHT, background)]:
        gap = Period(reached, p.start, background)
        blocks.append((gap, IDLE, _times(gap)))  # not drawn if empty
        reached = max(reached, p.end)
    _show_bars(_bar(blocks) + HOURS)


def _boiler_timeline(
    boiler: list[Period], rooms: list[tuple[str, list[tuple[Period, bool]]]]
) -> None:
    """The main bar, with a bar below it for each room on the same time axis."""
    background = min(p.celsius for p in boiler)

    def tooltip(period: Period) -> str:
        names = [
            name
            for name, parts in rooms
            if any(
                p.celsius > background and p.start < period.end and p.end > period.start
                for p, _ in parts
            )
        ]
        return f"{_times(period)}: {', '.join(names) or 'no rooms heating'}"

    main = [(p, HEATING if p.celsius > background else IDLE, tooltip(p)) for p in boiler]
    cells = f"<strong>Boiler</strong>{_bar(main)}"
    for name, parts in rooms:
        blocks: list[tuple[Period, str, str]] = []
        for p, leads in parts:
            style = HEATING if leads else SUPPORTING
            if p.celsius <= background:
                style = IDLE
                if blocks and blocks[-1][1] == IDLE and blocks[-1][0].celsius == p.celsius:
                    p = Period(blocks.pop()[0].start, p.end, p.celsius)
            blocks.append((p, style, f"{name} {_times(p)}"))
        cells += f"<span>{html.escape(name)}</span>{_bar(blocks, height=20)}"
    _show_bars(
        '<div style="display:grid;grid-template-columns:minmax(70px,auto) 1fr;'
        f'gap:6px 12px;align-items:center;font-size:14px">{cells}<span></span>'
        f"{HOURS}</div>"
    )


def _temperature(label: str, key: str, value: float, **options) -> float:
    state.setdefault(key, value)
    return st.number_input(
        label,
        min_value=LOW,
        max_value=HIGH,
        step=TEMPERATURE_STEP,
        format="%.1f",
        key=key,
        **options,
    )


def _insert_button(rows: list[dict], index: int) -> None:
    """A button to add a period before rows[index], if there is room for one."""
    if index:
        before, after = (_periods([row])[0] for row in rows[index - 1 : index + 1])
        gap = (before.end, after.start)
    else:
        gap = (0, _periods(rows)[0].start)  # from midnight to the earliest period
    if gap[1] - gap[0] < MIN_GAP:
        return
    st.button(
        f"Add between {format_time(gap[0])} and {format_time(gap[1])}",
        key=f"insert-{rows[index]['id']}",
        icon=":material/add:",
        on_click=_insert_row,
        args=(rows, index, gap),
    )


def _period_editor(kind: str, draft: dict) -> None:
    # Take in every edited time first, as the insert buttons look at the next row.
    for row in draft[kind]:
        for edge in ("start", "end"):
            row[edge] = state.setdefault(f"{edge}-{row['id']}", row[edge])
    for index, row in enumerate(draft[kind]):
        _insert_button(draft[kind], index)
        with st.container(horizontal=True, vertical_alignment="bottom"):
            for edge, label in (("start", "From"), ("end", "To")):
                row[edge] = st.time_input(
                    label,
                    key=f"{edge}-{row['id']}",
                    step=900,
                    width=130,
                    required=True,
                )
            row["celsius"] = _temperature(
                "°C", f"celsius-{row['id']}", row["celsius"], width=150
            )
            st.button(
                "Remove",
                key=f"remove-{row['id']}",
                on_click=_remove_row,
                args=(draft[kind], row["id"]),
            )
    if not draft[kind]:
        st.write("No heating periods.")
    label, last_end = "Add heating period", _last_end(draft[kind])
    if draft[kind] and MIDNIGHT - last_end >= MIN_GAP:
        label = f"Add between {format_time(last_end)} and {format_time(MIDNIGHT)}"
    st.button(
        label,
        key=f"add-{kind}",
        icon=":material/add:",
        on_click=_add_row,
        args=(draft[kind],),
    )
    _timeline(_periods(draft[kind]), draft["background"])


def _status(t: Thermostat, in_step: bool) -> None:
    with st.container(horizontal=True):
        if not t.online:
            st.badge("Offline", icon=":material/wifi_off:", color="red")
        if in_step:
            st.badge("Schedule is in Hive", icon=":material/check:", color="green")
        else:
            st.badge("Hive has a different schedule", color="orange")
        if t.mode is not Mode.SCHEDULE:
            st.badge("Not in Schedule mode, so not following it", color="orange")


def _plan_editor(item_id: str, plan: Plan) -> bool:
    """Controls for the three schedules. True if there are unsaved changes."""
    draft = _draft(item_id, plan)
    for tab, kind in zip(st.tabs([KIND_LABELS[k] for k in KINDS]), KINDS):
        with tab:
            _period_editor(kind, draft)
    draft["background"] = _temperature(
        "Temperature outside heating periods (°C)",
        f"background-{item_id}",
        draft["background"],
        width=300,
    )
    return not _drafted(item_id, False).same_periods(plan)


def _save_buttons(
    item_id: str,
    label: str,
    changed: bool,
    on_click: Callable | None = None,
    args: tuple = (),
) -> bool:
    """Save, and Cancel changes if there are any. True if Save was clicked."""
    with st.container(horizontal=True, vertical_alignment="center"):
        clicked = st.button(label, type="primary", on_click=on_click, args=args)
        if changed:
            st.button("Cancel changes", on_click=_discard_draft, args=(item_id,))
            st.write("You have unsaved changes.")
    return clicked


@st.dialog("Replace every schedule?")
def _confirm_all(rooms: list[Thermostat]) -> None:
    st.warning(
        "This replaces the Weekday, Weekend and Holiday schedules of "
        f"{', '.join(r.name for r in rooms)}, including any changes you made to them "
        "on their own. It can't be undone."
    )
    st.write("Nothing goes to the thermostats until you press Send to Hive.")
    with st.container(horizontal=True):
        # st.rerun() closes the dialog.
        if st.button(
            "Replace all", type="primary", on_click=_save_all_draft, args=(rooms,)
        ):
            st.rerun()
        if st.button("Cancel"):
            st.rerun()


def _room_editor(room: Thermostat, saved: Plan | None) -> None:
    plan = saved or plan_from_hive(room.schedule)
    st.subheader(room.name, anchor=False)
    _status(room, saved is None or same_week(room.schedule, saved.hive_week()))

    holiday_key = f"holiday-{room.id}-{plan.holiday_on}"
    st.toggle(
        "Holiday schedule on",
        plan.holiday_on,
        key=holiday_key,
        on_change=_switch_holiday,
        args=([room], holiday_key),
        help="While on, every day uses the Holiday periods, until you turn it off.",
    )
    changed = _plan_editor(room.id, plan)
    _save_buttons(room.id, "Save", changed, _save_draft, (room, plan.holiday_on))


def _all_editor(
    boilers: list[Thermostat], rooms: list[Thermostat], plans: dict[str, Plan]
) -> None:
    st.subheader("All", anchor=False)
    st.write(
        "Saving here replaces the schedules of every thermostat except the main one. "
        "You can then change each one on its own."
    )
    # Until first saved, start from the main schedule, which covers the rooms.
    saved = plans.get(ALL)
    plan = saved or plan_from_hive(boilers[0].schedule if boilers else None)

    if saved:
        own = [r.name for r in rooms if not _current_plan(r, plans).same_periods(saved)]
        if own:
            st.info(f"Different from All, and replaced if you save: {', '.join(own)}")
    on = [r.name for r in rooms if _current_plan(r, plans).holiday_on]
    all_on = len(on) == len(rooms)
    # The key changes with the rooms' switches, so the toggle always shows them.
    holiday_key = f"holiday-{ALL}-{len(on)}"
    st.toggle(
        "Holiday schedule on for all",
        all_on,
        key=holiday_key,
        on_change=_switch_holiday,
        args=(rooms, holiday_key),
        help="Switches every thermostat at once. Each uses its own Holiday periods.",
    )
    if on and not all_on:
        st.caption(f"Holiday is on for: {', '.join(on)}")
    changed = _plan_editor(ALL, plan)
    if _save_buttons(ALL, f"Save to all {len(rooms)} thermostats", changed):
        _confirm_all(rooms)


def _boiler_view(
    boiler: Thermostat,
    rooms: list[Thermostat],
    plans: dict[str, Plan],
) -> None:
    st.subheader(boiler.name, anchor=False)
    st.write(
        "This controls the boiler. Its schedule is worked out from the rooms: at any "
        "time it asks for the highest temperature that any room is set to."
    )
    try:
        weeks = _room_weeks(rooms, plans, sent=True)
        week = boiler_week(weeks)
    except (HiveError, ScheduleError, ValueError) as err:
        st.warning(f"The schedule can't be worked out. {err}")
        return
    in_step = same_week(boiler.schedule, week)
    _status(boiler, in_step)
    if not in_step:
        st.warning(
            "The schedule in Hive is different. Below is what it will be once "
            "everything is sent to Hive."
        )

    # Show days together when the boiler and every room are the same.
    exact = boiler_week(weeks, limit=None)
    boiler_days, highest = day_periods(week), day_periods(exact)
    room_days = [day_periods(w) for w in weeks]
    alike: list[tuple[list[str], tuple]] = []
    for day in DAYS:
        parts = [
            (room.name, contributions(days[day], highest[day]))
            for room, days in zip(rooms, room_days)
        ]
        content = (boiler_days[day], parts)
        match = next((days for days, c in alike if c == content), None)
        if match:
            match.append(day)
        else:
            alike.append(([day], content))
    for days, content in alike:
        st.markdown(f"**{_day_names(days)}**")
        _boiler_timeline(*content)
    st.caption(
        "Dark: this room sets the boiler's temperature, alone or with others. "
        "Light: it is heating, but another room asks for more."
    )
    if not same_week(week, exact):
        st.caption(
            "Hive allows 6 changes a day, so some periods are joined at the higher "
            "temperature. The boiler covers slightly more than the rooms need."
        )


def _day_names(days: list[str]) -> str:
    if days == list(DAYS):
        return "Every day"
    if days == list(DAYS[:5]):
        return "Monday to Friday"
    if days == list(DAYS[5:]):
        return "Saturday and Sunday"
    return ", ".join(day.capitalize() for day in days)


def schedule_page(thermostats: list[Thermostat]) -> None:
    if error := state.get("schedule_error"):
        st.error(error)

    boilers, rooms = _split(sorted(thermostats, key=lambda t: t.name.lower()))
    names = {t.id: t.name for t in [*rooms, *boilers]}
    if rooms:
        names = {ALL: "All"} | names
    if state.get("thermostat_choice") not in names:
        state.thermostat_choice = next(iter(names))
    st.pills(
        "Thermostat",
        list(names),
        format_func=names.get,
        key="thermostat_choice",
        required=True,
        label_visibility="collapsed",
    )
    choice, plans = state.thermostat_choice, STORE.load()
    with st.container(border=True):
        if choice == ALL:
            _all_editor(boilers, rooms, plans)
            return
        chosen = next(t for t in thermostats if t.id == choice)
        if chosen.is_main:
            _boiler_view(chosen, rooms, plans)
        else:
            _room_editor(chosen, plans.get(chosen.id))
