"""Streamlit UI for Hive thermostats. Start it with run.bat.

This file has sign-in, the Refresh and Send to Hive buttons, and the Thermostats
screen. schedule_page.py has the Schedules screen, which is the main one.
"""

import time
from collections.abc import Callable
from datetime import datetime

import streamlit as st

from hive_client import (
    TEMPERATURE_STEP,
    HiveClient,
    HiveConnectionError,
    HiveError,
    HiveReauthRequired,
    LoginResult,
    Mode,
    Thermostat,
)
from schedule_page import schedule_page, send_all, unsent

POLL_S = 60
SETTLE_S = 1  # pause after a change, so Hive reports the new state
LOW_BATTERY = 20
BOOST_MINUTES = (15, 30, 60, 120, 180)
BOOST_CELSIUS = 21.0  # what a boost heats to, unless changed on the card
MODE_LABELS = {Mode.SCHEDULE: "Schedule", Mode.MANUAL: "Manual", Mode.OFF: "Off"}

# Streamlit has no theme setting for this. The tint is see-through, so it suits the
# light and dark themes. Main actions (type="primary") keep their solid colour.
BUTTON_STYLE = """<style>
[data-testid="stBaseButton-secondary"], [data-testid="stPopoverButton"] {
    background-color: rgba(13, 148, 136, .15);
    border-color: rgba(13, 148, 136, .45);
}
[data-testid="stBaseButton-secondary"]:hover:enabled,
[data-testid="stPopoverButton"]:hover:enabled {
    background-color: rgba(13, 148, 136, .28);
}
[data-testid="stBaseButton-secondary"]:disabled,
[data-testid="stBaseButton-primary"]:disabled,
[data-testid="stPopoverButton"]:disabled {
    background-color: rgba(13, 148, 136, .06);
    border-color: rgba(13, 148, 136, .15);
}
</style>"""

state = st.session_state


@st.cache_resource(show_spinner="Connecting to Hive…")
def get_client() -> HiveClient:
    """One shared connection, resumed from the saved sign-in if there is one."""
    return HiveClient.restore() or HiveClient()


# -------------------------------------------------------------------- sign-in


def _attempt(action: Callable[[], object]) -> None:
    state.pop("login_error", None)
    try:
        action()
    except HiveError as err:
        state.login_error = str(err)


def _submit_login(client: HiveClient) -> None:
    email, password = state.email, state.password
    state.password = ""  # never keep it in the browser session
    if not email or not password:
        state.login_error = "Enter your email address and password."
        return

    def sign_in() -> None:
        if client.login(email, password) is LoginResult.SIGNED_IN:
            state.pop("snapshot", None)

    _attempt(sign_in)


def _submit_code(client: HiveClient) -> None:
    code, state.code = state.code, ""
    _attempt(lambda: client.submit_sms_code(code))


def login_page(client: HiveClient) -> None:
    st.title("Hive heating")
    if error := state.get("login_error"):
        st.error(error)
    if client.awaiting_sms_code:
        with st.form("sms"):
            st.write("Hive has sent a code to your phone.")
            st.text_input("Code", key="code", autocomplete="one-time-code")
            st.form_submit_button(
                "Continue", type="primary", on_click=_submit_code, args=(client,)
            )
        st.button("Start again", on_click=client.cancel_login)
        return
    with st.form("login"):
        st.text_input("Hive email", key="email", autocomplete="username")
        st.text_input(
            "Password",
            key="password",
            type="password",
            autocomplete="current-password",
        )
        st.form_submit_button(
            "Sign in", type="primary", on_click=_submit_login, args=(client,)
        )
    st.caption("Your password is only used to sign in to Hive and is not saved.")


# ---------------------------------------------------------------- thermostats


def _apply(message: str, action: Callable[[], None]) -> None:
    """Send a change to Hive, then force fresh data and fresh controls."""
    try:
        action()
    except HiveReauthRequired:
        pass  # the page shows the sign-in form on this same rerun
    except (HiveError, ValueError) as err:
        state.action_error = f"That change was not made. {err}"
    else:
        state.pop("action_error", None)
        state.toast = message
        time.sleep(SETTLE_S)
    _reset_controls()


def _reset_controls() -> None:
    """Reload from Hive on this rerun, and rebuild every control from the answer."""
    state.pop("fetched_at", None)
    state.generation = state.get("generation", 0) + 1


def _apply_to_all(
    message: str, action: Callable[[Thermostat], None], thermostats: list[Thermostat]
) -> None:
    """Change every thermostat, in the order given.

    One failing, for example because it is offline, does not stop the others.
    """
    state.pop("action_error", None)
    problems = []
    for t in thermostats:
        try:
            action(t)
        except HiveReauthRequired:
            _reset_controls()
            return  # the page shows the sign-in form on this same rerun
        except HiveConnectionError as err:
            problems.append(str(err))
            break  # the others would fail too
        except (HiveError, ValueError) as err:
            problems.append(str(err))
    if problems:
        state.action_error = f"Not every thermostat was changed. {' '.join(problems)}"
    else:
        state.toast = message
    time.sleep(SETTLE_S)
    _reset_controls()


def _load(client: HiveClient) -> list[Thermostat] | None:
    """Return thermostats, asking Hive only when the last answer is old."""
    if time.time() - state.get("fetched_at", 0) >= POLL_S - 5:
        try:
            state.snapshot = client.thermostats()
            state.snapshot_time = datetime.now()
            state.pop("fetch_error", None)
        except HiveReauthRequired:
            raise
        except HiveError as err:
            state.fetch_error = str(err)
        state.fetched_at = time.time()
    return state.get("snapshot")


def _degrees(value: float | None) -> str:
    return "–" if value is None else f"{value:.1f}°"


def _status(t: Thermostat) -> None:
    with st.container(horizontal=True):
        if not t.online:
            st.badge("Offline", icon=":material/wifi_off:", color="red")
        elif t.is_heating:
            st.badge("Heating", icon=":material/mode_heat:", color="orange")
        else:
            st.badge("Idle", color="gray")
        if t.is_boosting:
            st.badge(f"Boost: {t.boost_minutes} min left", color="violet")
        if t.battery_percent is not None and t.battery_percent <= LOW_BATTERY:
            st.badge(f"Battery {t.battery_percent}%", color="red")


def _card(client: HiveClient, t: Thermostat) -> None:
    # Including the generation resets every control to Hive's state after a change.
    prefix = f"{t.id}-{state.get('generation', 0)}-{t.mode}-{t.target_temperature}"
    mode_key, target_key = f"mode-{prefix}", f"target-{prefix}"

    def change_mode() -> None:
        mode = state[mode_key]
        if mode is not None and (mode != t.mode or t.is_boosting):
            _apply(
                f"{t.name}: {MODE_LABELS[mode]}", lambda: client.set_mode(t, mode)
            )

    def change_target() -> None:
        target = state[target_key]
        _apply(
            f"{t.name}: target {_degrees(target)}",
            lambda: client.set_target_temperature(t, target),
        )

    with st.container(border=True):
        st.subheader(t.name, anchor=False)
        _status(t)
        now, target = st.columns(2)
        now.metric(
            "Now" if t.online else "Last reading", _degrees(t.current_temperature)
        )
        target.metric("Target", _degrees(t.target_temperature))
        if t.is_main:
            _main_controls(client, t, prefix)
            return

        st.segmented_control(
            f"{t.name} mode",
            list(MODE_LABELS),
            default=t.mode,
            format_func=MODE_LABELS.get,
            key=mode_key,
            on_change=change_mode,
            disabled=not t.online,
            label_visibility="collapsed",
        )

        target_locked = not t.online or (t.mode is Mode.OFF and not t.is_boosting)
        with st.container(horizontal=True, vertical_alignment="bottom"):
            st.number_input(
                "New target (°C)",
                min_value=t.min_temperature,
                max_value=t.max_temperature,
                value=_starting_value(t, t.target_temperature),
                step=TEMPERATURE_STEP,
                format="%.1f",
                key=target_key,
                disabled=target_locked,
                help="In Schedule mode this lasts until the next time slot.",
            )
            st.button(
                "Set",
                key=f"set-{prefix}",
                on_click=change_target,
                disabled=target_locked,
            )
        _boost(client, t, prefix)


def _main_controls(client: HiveClient, t: Thermostat, prefix: str) -> None:
    """The boiler follows the rooms, so only offer to put it back on schedule."""
    st.caption("Controls the boiler. It follows the rooms' schedules.")
    if t.mode is not Mode.SCHEDULE or t.is_boosting:
        st.warning("It is not following its schedule at the moment.")
        st.button(
            "Put back on schedule",
            key=f"schedule-{prefix}",
            on_click=_apply,
            args=(f"{t.name}: Schedule", lambda: client.set_mode(t, Mode.SCHEDULE)),
            disabled=not t.online,
        )


def _starting_value(t: Thermostat, celsius: float | None) -> float:
    """Fit a temperature to the control's range and step."""
    value = t.min_temperature if celsius is None else celsius
    value = round(value / TEMPERATURE_STEP) * TEMPERATURE_STEP
    return min(max(value, t.min_temperature), t.max_temperature)


def _boost(client: HiveClient, t: Thermostat, prefix: str) -> None:
    if t.is_boosting:
        st.button(
            "Stop boost",
            key=f"stop-{prefix}",
            on_click=_apply,
            args=(f"{t.name}: boost stopped", lambda: client.cancel_boost(t)),
            disabled=not t.online,
        )
        return

    minutes_key, heat_key = f"minutes-{prefix}", f"heat-{prefix}"

    def start() -> None:
        minutes, celsius = state[minutes_key], state[heat_key]
        _apply(
            f"{t.name}: boosting to {_degrees(celsius)}",
            lambda: client.start_boost(t, minutes, celsius),
        )

    with st.popover("Boost", icon=":material/bolt:", disabled=not t.online):
        st.selectbox(
            "For",
            BOOST_MINUTES,
            index=1,
            format_func=lambda m: f"{m} minutes" if m < 60 else f"{m // 60} h",
            key=minutes_key,
        )
        st.number_input(
            "Heat to (°C)",
            min_value=t.min_temperature,
            max_value=t.max_temperature,
            value=_starting_value(t, BOOST_CELSIUS),
            step=TEMPERATURE_STEP,
            format="%.1f",
            key=heat_key,
        )
        st.button("Start boost", key=f"boost-{prefix}", type="primary", on_click=start)


def _all_controls(client: HiveClient, ordered: list[Thermostat]) -> None:
    """Buttons that act on every thermostat. `ordered` has the main one first."""

    def boost(minutes: int) -> Callable[[Thermostat], None]:
        return lambda t: client.start_boost(
            t, minutes, _starting_value(t, BOOST_CELSIUS)
        )

    # The boiler is switched on before the rooms, and off after them.
    buttons = (
        ("Off", lambda t: client.set_mode(t, Mode.OFF), ordered[::-1]),
        ("Schedule", lambda t: client.set_mode(t, Mode.SCHEDULE), ordered),
        ("Boost 1H", boost(60), ordered),
        ("Boost 2H", boost(120), ordered),
    )
    st.subheader("All thermostats", anchor=False)
    with st.container(horizontal=True):
        for label, action, thermostats in buttons:
            st.button(
                label,
                key=f"everything-{label}",
                on_click=_apply_to_all,
                args=(f"All thermostats: {label}", action, thermostats),
                disabled=not any(t.online for t in ordered),
            )
    st.caption(f"Includes the main thermostat. Boost heats to {BOOST_CELSIUS:g}°.")


def _load_or_sign_in(client: HiveClient) -> list[Thermostat] | None:
    if not client.is_signed_in:
        st.rerun()
    try:
        return _load(client)
    except HiveReauthRequired as err:
        state.login_error = str(err)
        st.rerun()


def _load_and_report(client: HiveClient) -> list[Thermostat]:
    """Load thermostats and show any messages; stop here if there are none."""
    thermostats = _load_or_sign_in(client)

    if message := state.pop("toast", None):
        st.toast(message)
    if error := state.get("action_error"):
        st.error(error)
    if error := state.get("fetch_error"):
        st.warning(f"Could not update. {error} Retrying every minute.")
    if thermostats is None:
        st.stop()
    if not thermostats:
        st.info("No thermostats were found on this Hive account.")
        st.stop()
    return thermostats


@st.fragment(run_every=POLL_S)
def dashboard(client: HiveClient) -> None:
    thermostats = _load_and_report(client)

    st.caption(f"Updated {state.snapshot_time:%H:%M:%S}")
    # Main thermostat first, then rooms by name.
    ordered = sorted(thermostats, key=lambda t: (not t.is_main, t.name.lower()))
    for start in range(0, len(ordered), 3):
        for column, thermostat in zip(st.columns(3), ordered[start : start + 3]):
            with column:
                _card(client, thermostat)
    _all_controls(client, ordered)


def _refresh_now() -> None:
    state.pop("fetched_at", None)
    state.pop("action_error", None)
    state.pop("schedule_problem", None)


def _sign_out(client: HiveClient) -> None:
    client.sign_out()
    state.clear()


def main() -> None:
    st.set_page_config("Hive heating", ":material/thermostat:", layout="wide")
    st.html(BUTTON_STYLE)
    if st.get_option("server.address") not in ("localhost", "127.0.0.1"):
        # Without this, anyone on the network could control the heating.
        st.error("For safety, this app only runs on this computer. Use run.bat.")
        st.stop()
    try:
        client = get_client()
    except HiveError as err:
        st.error(str(err))
        st.button("Try again")
        st.stop()
    if not client.is_signed_in:
        login_page(client)
        return
    waiting = unsent(_load_or_sign_in(client) or [])
    with st.container(horizontal=True, vertical_alignment="center"):
        st.title("Hive heating", anchor=False)
        st.button("Refresh", icon=":material/refresh:", on_click=_refresh_now)
        st.button(
            "Send to Hive",
            icon=":material/send:",
            type="primary",
            on_click=send_all,
            args=(client,),
            disabled=not waiting,
            help="Sends all saved schedules to the thermostats.",
        )
        st.button("Sign out", on_click=_sign_out, args=(client,))
    if waiting:
        st.caption(f"Schedules not in Hive yet: {', '.join(waiting)}")
    if problem := state.get("schedule_problem"):
        st.error(f"Not everything was sent to Hive. {problem}")
    page = st.segmented_control(
        "Screen",
        ["Schedules", "Thermostats"],
        default="Schedules",
        key="screen",
        required=True,
        label_visibility="collapsed",
    )
    if page == "Schedules":
        schedule_page(_load_and_report(client))
    else:
        dashboard(client)


main()
