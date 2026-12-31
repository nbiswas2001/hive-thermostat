"""UI tests: the real app.py runs against a fake client with made-up rooms."""

import re
from dataclasses import replace
from datetime import time
from pathlib import Path

import pytest
import streamlit as st
from streamlit import config
from streamlit.components.v2.component_manager import BidiComponentManager
from streamlit.testing.v1 import AppTest

import hive_client as hc
import schedule_page
from hive_client import LoginResult, Mode, Thermostat
from schedules import DAYS, Period, PlanStore, day_periods

SEND = "Send to Hive"
EVERYTHING = ["Off", "Schedule", "Boost 1H", "Boost 2H"]  # act on all thermostats
APP = str(Path(__file__).with_name("app.py"))

LOUNGE = Thermostat(
    id="a", type="trvcontrol", name="Lounge", online=True, mode=Mode.SCHEDULE,
    current_temperature=18.2, target_temperature=19.0, min_temperature=5.0,
    max_temperature=32.0, is_heating=True, boost_minutes=None, battery_percent=80,
)  # fmt: skip
MAIN = replace(LOUNGE, id="m", type="heating", name="Main", is_heating=False)
ATTIC = replace(LOUNGE, id="o", name="Attic", online=False, battery_percent=10)


class FakeClient:
    def __init__(self, rooms=(), signed_in=True):
        self.rooms = {t.id: t for t in rooms}
        self.is_signed_in, self.awaiting_sms_code = signed_in, False
        self.calls, self.fetches, self.fail = [], 0, None

    def thermostats(self):
        self.fetches += 1
        if self.fail:
            if isinstance(self.fail, hc.HiveReauthRequired):
                self.is_signed_in = False
            raise self.fail
        return list(self.rooms.values())

    def _change(self, t, call, **fields):
        self.calls.append(call)
        if self.fail:
            raise self.fail
        self.rooms[t.id] = replace(t, **fields)

    def set_mode(self, t, mode):
        self._change(t, ("mode", t.id, mode), mode=mode, boost_minutes=None)

    def set_target_temperature(self, t, celsius):
        self._change(t, ("target", t.id, celsius), target_temperature=celsius)

    def start_boost(self, t, minutes, celsius):
        self._change(t, ("boost", t.id, minutes, celsius), boost_minutes=minutes)

    def set_schedule(self, t, week):
        self._change(t, ("schedule", t.id, week), schedule=week)

    def cancel_boost(self, t):
        self._change(t, ("cancel", t.id), boost_minutes=None)

    def login(self, email, password):
        self.calls.append(("login", email, password))
        if password == "wrong":
            raise hc.HiveCredentialsError("Wrong email address or password.")
        self.awaiting_sms_code = True
        return LoginResult.SMS_CODE_REQUIRED

    def submit_sms_code(self, code):
        if code != "123456":
            raise hc.HiveCodeError("That code was not accepted.")
        self.awaiting_sms_code, self.is_signed_in = False, True

    def cancel_login(self):
        self.awaiting_sms_code = False

    def sign_out(self):
        self.is_signed_in = False


@pytest.fixture
def run(monkeypatch, tmp_path):
    monkeypatch.setattr(schedule_page, "STORE", PlanStore(tmp_path / "plans.json"))
    # AppTest scans every installed package on each run, looking for custom
    # components. This app has none, and the scan is slow on a busy computer.
    monkeypatch.setattr(
        BidiComponentManager, "discover_and_register_components", lambda *a, **k: None
    )
    config.set_option("server.address", "localhost")

    def start(client, screen="Thermostats"):
        st.cache_resource.clear()
        monkeypatch.setattr(hc.HiveClient, "restore", lambda: client)
        at = AppTest.from_file(APP, default_timeout=60)
        at.session_state["screen"] = screen
        return check(at.run())

    yield start
    st.cache_resource.clear()


def check(at):
    assert not at.exception
    return at


def widget(at, kind, key_start):
    return next(w for w in getattr(at, kind) if w.key and w.key.startswith(key_start))


def test_main_thermostat_first_and_offline_locked(run):
    at = run(FakeClient([LOUNGE, ATTIC, MAIN]))
    assert [s.value for s in at.subheader] == ["Main", "Attic", "Lounge", "All thermostats"]
    assert widget(at, "button", "set-o").disabled
    assert widget(at, "number_input", "target-o").disabled
    assert not widget(at, "button", "set-a").disabled


def test_main_thermostat_can_only_be_put_back_on_schedule(run):
    client = FakeClient([MAIN])
    at = run(client)
    assert not at.number_input and not at.selectbox
    assert [b.label for b in at.button] == ["Refresh", SEND, "Sign out", *EVERYTHING]
    client = FakeClient([replace(MAIN, mode=Mode.OFF)])
    at = run(client)
    check(widget(at, "button", "schedule-m").click().run())
    assert client.calls == [("mode", "m", Mode.SCHEDULE)]


def test_set_target(run):
    client = FakeClient([LOUNGE, replace(MAIN, type="trvcontrol")])
    at = run(client)
    widget(at, "number_input", "target-a").set_value(20.5)
    check(widget(at, "button", "set-a").click().run())
    assert client.calls == [("target", "a", 20.5)]
    assert client.fetches == 2  # refreshed after the change
    assert widget(at, "number_input", "target-a").value == 20.5
    assert widget(at, "number_input", "target-m").value == 19.0


def test_change_mode(run):
    client = FakeClient([LOUNGE])
    at = run(client)
    check(widget(at, "segmented_control", "mode-a").set_value(Mode.OFF).run())
    assert client.calls == [("mode", "a", Mode.OFF)]
    assert widget(at, "button", "set-a").disabled  # no target while off


def test_boost_start_and_stop(run):
    client = FakeClient([LOUNGE])
    at = run(client)
    widget(at, "selectbox", "minutes-a").set_value(60)
    widget(at, "number_input", "heat-a").set_value(22.0)
    check(widget(at, "button", "boost-a").click().run())
    check(widget(at, "button", "stop-a").click().run())
    assert client.calls == [("boost", "a", 60, 22.0), ("cancel", "a")]


@pytest.mark.parametrize(
    "label, calls",
    [  # the boiler comes on first and goes off last
        ("Off", [("mode", "a", Mode.OFF), ("mode", "m", Mode.OFF)]),
        ("Schedule", [("mode", "m", Mode.SCHEDULE), ("mode", "a", Mode.SCHEDULE)]),
        ("Boost 1H", [("boost", "m", 60, 21.0), ("boost", "a", 60, 21.0)]),
        ("Boost 2H", [("boost", "m", 120, 21.0), ("boost", "a", 120, 21.0)]),
    ],
)
def test_buttons_for_all_thermostats(run, label, calls):
    client = FakeClient([LOUNGE, MAIN])
    at = run(client)
    assert [b.label for b in at.button][-4:] == EVERYTHING
    check(button(at, label).click().run())
    assert client.calls == calls
    assert client.fetches == 2 and not at.error


def test_all_buttons_carry_on_past_an_offline_thermostat(run):
    client = FakeClient([LOUNGE, ATTIC, MAIN])
    at = run(client)
    real = client.set_mode

    def refuse_offline(t, mode):
        if not t.online:
            raise hc.HiveError(f"{t.name} is offline.")
        real(t, mode)

    client.set_mode = refuse_offline
    check(button(at, "Off").click().run())
    assert [c[1] for c in client.calls] == ["a", "m"]
    assert at.error[0].value == "Not every thermostat was changed. Attic is offline."


def test_all_buttons_stop_when_the_connection_is_lost(run):
    client = FakeClient([LOUNGE, MAIN])
    at = run(client)
    client.fail = hc.HiveConnectionError("Could not reach Hive.")
    check(button(at, "Off").click().run())
    assert len(client.calls) == 1
    assert "Not every thermostat" in at.error[0].value


def test_all_buttons_return_to_login_when_sign_in_expires(run):
    client = FakeClient([LOUNGE, MAIN])
    at = run(client)

    def expired(t, mode):
        client.calls.append(t.id)
        client.is_signed_in = False
        raise hc.HiveReauthRequired("Your Hive sign-in has expired.")

    client.set_mode = expired
    check(button(at, "Off").click().run())
    assert client.calls == ["a"] and at.text_input(key="email")


def test_all_buttons_are_locked_when_everything_is_offline(run):
    at = run(FakeClient([ATTIC]))
    assert all(button(at, label).disabled for label in EVERYTHING)


def test_failed_change_is_reported_and_controls_reset(run):
    client = FakeClient([LOUNGE])
    at = run(client)
    client.fail = hc.HiveConnectionError("Could not reach Hive.")
    check(widget(at, "segmented_control", "mode-a").set_value(Mode.OFF).run())
    assert "not made" in at.error[0].value
    assert "Could not update" in at.warning[0].value
    assert widget(at, "segmented_control", "mode-a").value == Mode.SCHEDULE


def test_moving_controls_does_not_refetch(run):
    client = FakeClient([LOUNGE])
    at = run(client)
    check(widget(at, "number_input", "target-a").set_value(21.0).run())
    assert client.fetches == 1 and client.calls == []


def test_odd_values_do_not_break_the_page(run):
    run(FakeClient([replace(LOUNGE, target_temperature=19.3), replace(
        ATTIC, mode=None, target_temperature=None, current_temperature=None,
        battery_percent=None)]))  # fmt: skip
    at = run(FakeClient([]))
    assert "No thermostats" in at.info[0].value


def test_sign_in_clears_password(run):
    client = FakeClient([LOUNGE], signed_in=False)
    at = run(client)

    def sign_in(password):
        at.text_input(key="email").set_value("me@example.com")
        at.text_input(key="password").set_value(password)
        check(at.button[0].click().run())

    sign_in("wrong")
    assert "Wrong email" in at.error[0].value
    assert at.text_input(key="password").value == ""
    sign_in("hunter2")
    assert "hunter2" not in str(at.session_state._state.filtered_state)
    at.text_input(key="code").set_value("0")
    check(at.button[0].click().run())
    assert "not accepted" in at.error[0].value
    at.text_input(key="code").set_value("123456")
    check(at.button[0].click().run())
    assert client.is_signed_in and not at.error


def test_expired_sign_in_returns_to_login(run):
    client = FakeClient([LOUNGE])
    client.fail = hc.HiveReauthRequired("Your Hive sign-in has expired.")
    at = run(client)
    assert at.text_input(key="email")
    assert "expired" in at.error[0].value


def test_sign_out(run):
    client = FakeClient([LOUNGE])
    at = run(client)
    check(next(b for b in at.button if b.label == "Sign out").click().run())
    assert not client.is_signed_in and at.text_input(key="email")


def test_refuses_to_run_on_the_network(run):
    client = FakeClient([LOUNGE])
    run(client)
    config.set_option("server.address", "0.0.0.0")
    at = check(AppTest.from_file(APP, default_timeout=60).run())
    assert "only runs on this computer" in at.error[0].value
    assert not at.subheader


# ---- schedules screen

DAY = [{"start": 360, "value": {"target": 20}}, {"start": 480, "value": {"target": 7}}]
WEEK = {day: DAY for day in DAYS}
SAVE = "Save"
HOME = [replace(t, schedule=WEEK) for t in (MAIN, LOUNGE, replace(LOUNGE, id="k", name="Kitchen"))]


def button(at, label):
    return next(b for b in at.button if b.label == label)


def send(at):
    if not button(at, SEND).disabled:
        check(button(at, SEND).click().run())


def save_and_send(at, label=SAVE):
    check(button(at, label).click().run())
    if label == SAVE_ALL:
        check(button(at, "Replace all").click().run())
    send(at)


def not_sent(at):
    """The names listed as not being in Hive yet."""
    start = "Schedules not in Hive yet: "
    text = next((c.value for c in at.caption if c.value.startswith(start)), start)
    return text.removeprefix(start)


def choose(at, thermostat_id):
    return check(widget(at, "pills", "thermostat_choice").set_value(thermostat_id).run())


def open_room(run, client, thermostat_id="a"):
    return choose(run(client, "Schedules"), thermostat_id)


def saved():
    return schedule_page.STORE.load()


def starts(week, day="monday"):
    return [s["start"] for s in week[day]]


def test_saving_a_room_widens_the_boiler_first(run):
    client = FakeClient(HOME)
    at = open_room(run, client)
    assert [p.label for p in at.pills] and client.calls == []
    check(widget(at, "button", "add-weekday").click().run())
    assert any("unsaved" in m.value for m in at.markdown)
    save_and_send(at)
    assert [c[1] for c in client.calls] == ["m", "a"]  # the kitchen is untouched
    for _, _, week in client.calls:
        assert starts(week) == [360, 480, 540, 660]
        assert starts(week, "sunday") == [360, 480]
    assert not any("unsaved" in m.value for m in at.markdown)

    client.calls.clear()  # already up to date: nothing to send
    save_and_send(at)
    assert client.calls == []


def test_boiler_is_trimmed_after_a_room_heats_less(run):
    late = {d: [DAY[0], {"start": 600, "value": {"target": 7}}] for d in DAYS}
    main, lounge, kitchen = HOME
    client = FakeClient([replace(main, schedule=late), replace(lounge, schedule=late), kitchen])
    at = open_room(run, client)
    for row in range(3):  # weekday, weekend and holiday all end at 08:00
        at.time_input[row * 2 + 1].set_value(time(8, 0))
    check(at.run())
    save_and_send(at)
    assert [c[1] for c in client.calls] == ["a", "m"]  # room first, then trim
    assert starts(client.rooms["m"].schedule) == [360, 480]


def test_room_is_not_changed_if_the_boiler_cannot_be(run):
    main, lounge, kitchen = HOME
    client = FakeClient([main, lounge, kitchen])
    at = open_room(run, client)
    check(widget(at, "button", "add-weekday").click().run())
    real = client.set_schedule

    def refuse_main(t, week):
        if t.is_main:
            raise hc.HiveError("Main is offline.")
        real(t, week)

    client.set_schedule = refuse_main
    save_and_send(at)
    assert client.calls == [] and "Main is offline" in at.error[0].value


def test_boiler_covers_a_room_that_could_not_be_updated(run):
    client = FakeClient(HOME)
    at = open_room(run, client)
    check(widget(at, "button", "add-weekday").click().run())
    real = client.set_schedule

    def refuse_room(t, week):
        if t.id == "a":
            raise hc.HiveError("Lounge is offline.")
        real(t, week)

    client.set_schedule = refuse_room
    save_and_send(at)
    assert starts(client.rooms["m"].schedule) == [360, 480, 540, 660]
    assert "Lounge is offline" in at.error[0].value
    assert not_sent(at) == "Lounge"
    choose(at, "k")  # sending another room must keep covering the lounge's plan
    check(widget(at, "button", "remove-").click().run())
    save_and_send(at)
    assert starts(client.rooms["k"].schedule) == [0]
    assert starts(client.rooms["m"].schedule) == [360, 480, 540, 660]


def test_main_thermostat_is_view_only(run):
    client = FakeClient(HOME)
    at = open_room(run, client, "m")
    assert not at.time_input and not at.number_input and not at.toggle
    assert [b.label for b in at.button] == ["Refresh", SEND, "Sign out"]
    assert any("Every day" in m.value for m in at.markdown)


def test_main_thermostat_shows_contributing_rooms(run):
    main, lounge, kitchen = HOME
    warm = {d: [{"start": 420, "value": {"target": 18}}, {"start": 540, "value": {"target": 7}}] for d in DAYS}
    warm["sunday"] = DAY  # so Sunday must be shown separately
    at = open_room(run, FakeClient([main, lounge, replace(kitchen, name="<Kit>", schedule=warm)]), "m")
    first, sunday = [h.proto.body for h in at.get("html") if "Boiler" in h.proto.body]
    assert "06:00–08:00: &lt;Kit&gt;, Lounge" in first  # both heat in the 20° period
    assert "08:00–09:00: &lt;Kit&gt;" in first
    assert "&lt;Kit&gt; 07:00–08:00" in first and "<Kit>" not in first
    assert "Lounge 06:00–08:00" in sunday and "09:00:" not in sunday


def bars(at):
    """The schedule bars: all the HTML except the button style."""
    html = [h.proto.body for h in at.get("html")]
    return [body for body in html if not body.startswith("<style>")]


def test_every_part_of_every_bar_shows_its_temperature(run):
    at = open_room(run, FakeClient(HOME))
    assert len(bars(at)) == 3  # weekday, weekend, holiday
    for bar in bars(at):
        assert re.findall(r">([\d.]+)°<", bar) == ["20", "7", "7"]
    check(widget(at, "button", "remove-").click().run())
    assert re.findall(r">([\d.]+)°<", bars(at)[0]) == ["7"]
    choose(at, "m")
    bar = next(h.proto.body for h in at.get("html") if "Boiler" in h.proto.body)
    assert re.findall(r">([\d.]+)°<", bar) == ["7", "20", "7"] * 3


def test_main_thermostat_out_of_step_can_be_updated(run):
    main, lounge, kitchen = HOME
    off = {d: [{"start": 0, "value": {"target": 7}}] for d in DAYS}
    client = FakeClient([replace(main, schedule=off), lounge, kitchen])
    at = open_room(run, client, "m")
    assert not_sent(at) == "Main"
    send(at)
    assert [c[1] for c in client.calls] == ["m"]
    assert day_periods(client.rooms["m"].schedule) == day_periods(WEEK)
    assert button(at, SEND).disabled and not_sent(at) == ""


def test_unreadable_room_stops_everything(run):
    main, lounge, kitchen = HOME
    client = FakeClient([main, lounge, replace(kitchen, schedule=None)])
    at = open_room(run, client)
    check(widget(at, "button", "add-weekday").click().run())
    save_and_send(at)
    assert client.calls == [] and "Kitchen" in at.error[0].value


def test_edits_reach_the_saved_plan(run):
    client = FakeClient(HOME)
    at = open_room(run, client)
    for hour in (5, 4, 3):  # repeated edits must all stick
        at.time_input[0].set_value(time(hour, 15))
        check(at.run())
        assert at.time_input[0].value == time(hour, 15)
    widget(at, "number_input", "celsius").set_value(21.5)
    widget(at, "number_input", "background").set_value(10.0)
    check(at.run())
    # Visiting another room or screen must not lose them.
    choose(at, "k")
    assert at.time_input[0].value == time(6, 0)
    check(widget(at, "segmented_control", "screen").set_value("Thermostats").run())
    check(widget(at, "segmented_control", "screen").set_value("Schedules").run())
    choose(at, "a")
    save_and_send(at)
    assert saved().keys() == {"a"}
    assert saved()["a"].weekday == [Period(195, 480, 21.5)]
    assert saved()["a"].background == 10.0


def test_period_can_be_added_between_two_others(run):
    evening = [
        {"start": 1020, "value": {"target": 21}},
        {"start": 1320, "value": {"target": 7}},
    ]
    week = {day: DAY + evening for day in DAYS}
    at = open_room(run, FakeClient([replace(t, schedule=week) for t in HOME]))
    # An edit to the later period must show in the button at once.
    at.time_input[2].set_value(time(16, 0))
    check(at.run())
    check(button(at, "Add between 08:00 and 16:00").click().run())
    assert [t.value.hour for t in at.time_input[:6]] == [6, 8, 11, 13, 16, 22]
    check(button(at, SAVE).click().run())
    assert saved()["a"].weekday == [
        Period(360, 480, 20.0), Period(660, 780, 20.0), Period(960, 1320, 21.0),
    ]  # fmt: skip


def test_period_can_be_added_before_the_first(run):
    at = open_room(run, FakeClient(HOME))
    widget(at, "number_input", "celsius").set_value(21.5)
    at.time_input[0].set_value(time(7, 0))
    check(at.run())
    check(button(at, "Add between 00:00 and 07:00").click().run())
    check(button(at, SAVE).click().run())
    assert saved()["a"].weekday == [Period(150, 270, 21.5), Period(420, 480, 21.5)]


@pytest.mark.parametrize("gap", [(480, 525), (490, 540), (485, 1015), (0, 1439)])
def test_inserted_period_stays_inside_the_gap(monkeypatch, gap):
    monkeypatch.setattr(schedule_page, "_row", lambda period: period)
    rows = [{"celsius": 20.0}, {}]
    schedule_page._insert_row(rows, 1, gap)
    assert gap[0] < rows[1].start < rows[1].end < gap[1]
    assert rows[1].end - rows[1].start <= 120


@pytest.mark.parametrize(
    "end, label, added",
    [
        (time(8), "Add between 08:00 and 00:00", (time(9), time(11))),
        (time(23), "Add between 23:00 and 00:00", (time(23, 15), time(23, 30))),
        (time(0), "Add heating period", None),  # no room after it
    ],
)
def test_last_add_button_names_the_time_left(run, end, label, added):
    at = open_room(run, FakeClient(HOME))
    at.time_input[1].set_value(end)
    check(at.run())
    assert widget(at, "button", "add-weekday").label == label
    if added:
        check(widget(at, "button", "add-weekday").click().run())
        assert (at.time_input[2].value, at.time_input[3].value) == added


def test_add_button_without_any_periods(run):
    at = open_room(run, FakeClient(HOME))
    check(widget(at, "button", "remove-").click().run())
    assert widget(at, "button", "add-weekday").label == "Add heating period"


def test_no_insert_button_without_room_for_a_period(run):
    later = [
        {"start": 510, "value": {"target": 21}},
        {"start": 600, "value": {"target": 7}},
    ]
    early = [{"start": 30, "value": {"target": 20}}, DAY[1]]  # from 00:30
    week = {day: early + later for day in DAYS}
    at = open_room(run, FakeClient([replace(t, schedule=week) for t in HOME]))
    assert not [b for b in at.button if b.key and b.key.startswith("insert-")]


def test_holiday_switch_is_per_room(run):
    client = FakeClient(HOME)
    at = open_room(run, client)
    # The last Remove button is for the only holiday period.
    check([b for b in at.button if b.label == "Remove"][-1].click().run())
    save_and_send(at)
    assert client.calls == []  # weekday and weekend are unchanged
    check(at.toggle[0].set_value(True).run())
    send(at)
    # The kitchen still heats, so the boiler does not change.
    assert [c[1] for c in client.calls] == ["a"]
    assert starts(client.rooms["a"].schedule) == [0]
    check(at.toggle[0].set_value(False).run())
    send(at)
    assert starts(client.rooms["a"].schedule) == [360, 480]


def test_invalid_schedule_is_not_saved_or_sent(run):
    client = FakeClient(HOME)
    at = open_room(run, client)
    at.time_input[0].set_value(time(9, 0))  # after its 08:00 end
    check(at.run())
    save_and_send(at)
    assert "must end later" in at.error[0].value
    assert client.calls == [] and saved() == {}
    assert at.time_input[0].value == time(9, 0)  # kept, so it can be corrected


SAVE_ALL = "Save to all 2 thermostats"


def test_all_overwrites_every_room_then_rooms_can_differ(run):
    client = FakeClient(HOME)
    at = open_room(run, client)
    check(widget(at, "button", "add-weekday").click().run())  # unsaved room edit
    choose(at, "all")
    assert client.calls == [] and saved() == {}
    assert at.time_input[0].value == time(6, 0)  # starts from the main schedule
    at.time_input[0].set_value(time(5, 0))
    check(at.run())
    save_and_send(at, SAVE_ALL)
    assert [c[1] for c in client.calls] == ["m", "a", "k"]  # the boiler first
    for week in (client.rooms[i].schedule for i in "mak"):
        assert starts(week) == [300, 480] and starts(week, "sunday") == [360, 480]
    assert saved().keys() == {"all", "a", "k"} and not at.info

    client.calls.clear()
    choose(at, "a")
    assert len(at.time_input) == 6  # the unsaved edit was replaced
    assert at.time_input[0].value == time(5, 0)
    at.time_input[0].set_value(time(4, 0))
    check(at.run())
    save_and_send(at)
    assert [c[1] for c in client.calls] == ["m", "a"]
    assert starts(client.rooms["k"].schedule) == [300, 480]
    choose(at, "all")
    assert at.info[0].value.endswith("save: Lounge")
    assert at.time_input[0].value == time(5, 0)
    save_and_send(at, SAVE_ALL)
    assert starts(client.rooms["a"].schedule) == [300, 480] and not at.info


def test_all_with_an_offline_room_updates_the_others(run):
    client = FakeClient(HOME)
    at = open_room(run, client, "all")
    at.time_input[0].set_value(time(5, 0))
    check(at.run())
    real = client.set_schedule

    def refuse_lounge(t, week):
        if t.id == "a":
            raise hc.HiveError("Lounge is offline.")
        real(t, week)

    client.set_schedule = refuse_lounge
    save_and_send(at, SAVE_ALL)
    assert [c[1] for c in client.calls] == ["m", "k"]
    assert "Lounge is offline" in at.error[0].value
    assert not_sent(at) == "Lounge"
    client.set_schedule = real
    send(at)
    assert [c[1] for c in client.calls] == ["m", "k", "a"]
    assert not at.error and not_sent(at) == ""


def test_invalid_all_changes_nothing(run):
    client = FakeClient(HOME)
    at = open_room(run, client, "all")
    at.time_input[0].set_value(time(9, 0))
    check(at.run())
    save_and_send(at, SAVE_ALL)
    assert "must end later" in at.error[0].value
    assert client.calls == [] and saved() == {}


def test_all_holiday_switch_keeps_each_rooms_schedules(run):
    client = FakeClient(HOME)
    at = open_room(run, client)
    at.time_input[4].set_value(time(7, 0))  # the lounge's own holiday start
    check(at.run())
    save_and_send(at)
    check(at.toggle[0].set_value(True).run())
    send(at)
    choose(at, "all")
    assert not at.toggle[0].value
    assert any("on for: Lounge" in c.value for c in at.caption)
    check(at.toggle[0].set_value(True).run())
    send(at)
    assert at.toggle[0].value
    assert starts(client.rooms["a"].schedule) == [420, 480]
    assert starts(client.rooms["k"].schedule) == [360, 480]
    save_and_send(at, SAVE_ALL)  # saving keeps the switches on
    assert all(saved()[i].holiday_on for i in "ak")
    check(at.toggle[0].set_value(False).run())
    send(at)
    assert not at.toggle[0].value
    assert not any(saved()[i].holiday_on for i in "ak")


def test_nothing_is_sent_until_the_send_button(run):
    client = FakeClient(HOME)
    at = open_room(run, client)
    assert button(at, SEND).disabled and not_sent(at) == ""
    check(widget(at, "button", "add-weekday").click().run())
    assert button(at, SEND).disabled  # not saved yet
    check(button(at, SAVE).click().run())
    choose(at, "k")
    check(at.toggle[0].set_value(True).run())
    at.time_input[0].set_value(time(5, 0))
    check(at.run())
    check(button(at, SAVE).click().run())
    assert client.calls == [] and saved().keys() == {"a", "k"}
    assert not_sent(at) == "Lounge, Main"  # the kitchen's holiday is the same
    choose(at, "m")  # shows what the boiler will do once sent
    bar = next(h.proto.body for h in at.get("html") if "Boiler" in h.proto.body)
    assert "09:00–11:00: Lounge" in bar
    assert "different" in at.warning[0].value
    check(widget(at, "segmented_control", "screen").set_value("Thermostats").run())
    send(at)  # works from either screen
    assert [c[1] for c in client.calls] == ["m", "a"]
    assert not_sent(at) == ""


def test_boiler_that_will_be_trimmed_is_listed(run):
    client = FakeClient([t for t in HOME if t.id != "k"])
    at = open_room(run, client)
    check(widget(at, "button", "remove-").click().run())  # no weekday heating
    check(button(at, SAVE).click().run())
    assert not_sent(at) == "Lounge, Main"
    send(at)
    assert [c[1] for c in client.calls] == ["a", "m"] and not_sent(at) == ""


def test_all_asks_before_overwriting(run):
    client = FakeClient(HOME)
    at = open_room(run, client, "all")
    at.time_input[0].set_value(time(5, 0))
    check(at.run())
    check(button(at, SAVE_ALL).click().run())
    assert "Kitchen, Lounge" in at.warning[0].value and saved() == {}
    check(button(at, "Cancel").click().run())
    assert not at.warning and saved() == {}
    assert at.time_input[0].value == time(5, 0)  # the edit is kept
    check(button(at, SAVE_ALL).click().run())
    check(button(at, "Replace all").click().run())
    assert not at.warning and saved().keys() == {"all", "a", "k"}
    assert client.calls == []


def test_cancel_changes_on_all(run):
    client = FakeClient(HOME)
    at = open_room(run, client)
    check(widget(at, "button", "add-weekday").click().run())  # a room's own edit
    choose(at, "all")
    assert "Cancel changes" not in [b.label for b in at.button]
    at.time_input[0].set_value(time(5, 0))
    widget(at, "number_input", "background").set_value(10.0)
    check(at.run())
    check(widget(at, "button", "add-weekday").click().run())
    check(button(at, "Cancel changes").click().run())
    assert len(at.time_input) == 6 and at.time_input[0].value == time(6, 0)
    assert widget(at, "number_input", "background").value == 7.0
    assert "Cancel changes" not in [b.label for b in at.button]
    assert client.calls == [] and saved() == {}
    choose(at, "a")
    assert len(at.time_input) == 8  # the room's edit is kept


def test_cancel_changes_on_a_room(run):
    client = FakeClient(HOME)
    at = open_room(run, client)
    at.time_input[0].set_value(time(5, 0))
    check(at.run())
    check(button(at, SAVE).click().run())
    choose(at, "k")
    check(widget(at, "button", "add-weekday").click().run())  # another room's edit
    choose(at, "a")
    assert "Cancel changes" not in [b.label for b in at.button]
    at.time_input[0].set_value(time(9, 0))  # not valid, but can still be cancelled
    check(at.run())
    check(button(at, SAVE).click().run())
    assert "must end later" in at.error[0].value
    check(button(at, "Cancel changes").click().run())
    assert at.time_input[0].value == time(5, 0)  # as last saved, not as in Hive
    assert "Cancel changes" not in [b.label for b in at.button] and not at.error
    choose(at, "k")
    assert len(at.time_input) == 8  # the other room's edit is kept
    assert client.calls == []
