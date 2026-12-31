# Hive thermostat app: design

Last updated: 2026-12-31

## Requirements

| # | Requirement | Status |
|---|---|---|
| R1 | A Streamlit app to control the user's Hive thermostats | Built; changes not yet confirmed on real thermostats |
| R2 | First, a module that interfaces with the thermostats | Done; sign-in and reading work with the real account |
| R3 | Then the UI, on top of that module. Its main purpose is setting schedules for all the devices (R7, R8, R15) | Built |
| R4 | Keep this document current with requirements and design choices, and refer to it each time | Ongoing |
| R5 | Credentials must not leak or be checked into git | Done; keep checking with every change |
| R6 | The user can log in to Hive from the UI | Built (email, password, SMS code); tested with a fake account only |
| R7 | Each thermostat is set on its own (user, 2026-12-27; replaces named groups, which were removed) | Built |
| R8 | Each thermostat has three schedules, Weekday, Weekend and Holiday, each with its own heating periods | Built; not yet confirmed on real thermostats |
| R9 | Holiday is an on/off switch (user's choice, 2026-12-27), now for each thermostat | Built |
| R10 | The main thermostat, "Thermostat", controls the boiler. It can't be set on its own, but its schedule can be viewed | Built |
| R11 | The main schedule covers all the others, so that no thermostat is on while the main one is off | Built; not yet confirmed on the real thermostat |
| R12 | The main schedule is calculated whenever schedules are changed | Built: its page updates on each save, and it reaches Hive with Send to Hive (R16) |
| R13 | The main thermostat's schedule view shows which thermostats contribute to each period | Built |
| R14 | Every bar always shows its temperatures, including outside heating periods and in short periods | Built |
| R15 | A virtual item, "All": saving its schedules overwrites every thermostat except the main one. Each can then be changed on its own (user, 2026-12-27) | Built; not yet confirmed on real thermostats |
| R16 | Saving only saves in the app. One "Send to Hive" button, next to Refresh, sends everything (user, 2026-12-27) | Built; not yet confirmed on real thermostats |
| R17 | Warn when All is saved (user, 2026-12-27) | Built |
| R18 | All and every room have a button to cancel unsaved changes (user, 2026-12-27) | Built |
| R19 | A heating period can easily be added in the middle of the day, not only at the end (user, 2026-12-28) | Built |
| R20 | Below all the thermostats on the Thermostats screen, four buttons act on every thermostat, including the main one: Off, Schedule, Boost 1H and Boost 2H (user, 2026-12-31) | Built; not yet confirmed on real thermostats |
| R21 | All buttons have a suitable light background, so that they stand out as buttons (user, 2026-12-31) | Built |

## Structure

| File | Purpose |
|---|---|
| `run.bat` | Starts the app |
| `app.py` | Streamlit UI: sign-in, loading data, the Refresh and Send to Hive buttons, and the Thermostats screen |
| `schedule_page.py` | The Schedules screen, which opens first: editors, saving, and `send_all()`, which sends to Hive |
| `schedules.py` | Heating periods, conversion to Hive's format, the boiler calculation, saving. No Hive calls or Streamlit |
| `plans.json` | The user's schedule for each room, and for "All", created by the app and kept out of git |
| `hive_client.py` | Everything that talks to Hive. No Streamlit code. Run directly, it signs in and lists thermostats without changing them |
| `test_app.py` | UI tests: the real `app.py` with a fake client and made-up rooms |
| `test_schedules.py` | Tests for conversion, the boiler calculation and saving |
| `test_hive_client.py` | Offline client tests; login, REST API and credential store are faked |
| `.streamlit/config.toml` | Localhost only, no usage statistics, no error details in the page |
| `requirements.txt` | Dependencies, installed in `.venv` (Python 3.12) |
| `.gitignore` | Keeps secrets, logs, `plans.json` and the virtual environment out of git |
| `CLAUDE.md` | Tells Claude Code to refer to and maintain this file |

## What the client does

- **Sign-in:** `login()`, `submit_sms_code()`, `awaiting_sms_code`, `cancel_login()`,
  `restore()`, `sign_out()`
- **Read:** `thermostats()` returns `Thermostat` snapshots: name, online, mode, current and
  target temperature, limits, heating now, boost minutes left, battery
- **Control:** `set_target_temperature()`, `set_mode()` (schedule / manual / off),
  `start_boost()`, `cancel_boost()`, `set_schedule()`
- Covers main thermostats (`heating`) and radiator valves (`trvcontrol`)

## What the UI does

- Resumes the saved sign-in, or shows the sign-in form and then the SMS code step.
- **Schedules screen:** choose a room, then edit its Weekday, Weekend and Holiday heating
  periods (from, to, temperature) and the temperature outside them. "Save" stores
  them in the app only. Choosing the main thermostat shows its schedule, as it will be once
  everything is sent, without any way to edit it.
- **Adding a period:** an "Add between 08:00 and 17:00" button sits between two periods, and
  one such as "Add between 00:00 and 06:00" before the first, where there is room. The last button, such as "Add between 22:00 and 00:00", adds one after the last
  period. It says "Add heating period" if there are no periods, or no room after the last.
- **All** (first on the Schedules screen) has the same editor. Saving it copies its schedules to
  every room's saved schedule. It first asks for
  confirmation. All also lists the rooms that now differ from it, and can turn Holiday on or off
  for every room.
- **Cancel changes** (next to Save, for All and each room) appears when there are unsaved edits. It
  puts that page back to what was last saved, or to its starting point if never saved.
- **Send to Hive** (next to Refresh, on both screens) sends every saved schedule that Hive does not
  have, and the main thermostat's. The thermostats affected are listed below it. It is disabled
  when there is nothing to send.
- **Thermostats screen:** the main thermostat first, then rooms by name. Each card has status,
  current and target temperature, mode, a new target with a Set button, and boost.
  The main one's card has no controls, except to put it back on schedule if it is in another mode.
- **All thermostats** (below the cards) has four buttons: Off, Schedule, Boost 1H and Boost 2H. Each acts
  at once on every thermostat, including the main one. Boost heats to 21°. Any thermostat that could
  not be changed is named in an error message. The buttons are locked if every thermostat is offline.
- Locks the controls of an offline thermostat, and the target of one that is off.
- Warns at 20% battery or below.
- Buttons have a light teal background, fainter when they can't be used. The main action, such as
  Save or Send to Hive, is solid red. Choices, such as the mode, are red only when selected.
- Has Refresh and Sign out buttons. Signing out also forgets this trusted device, so the next
  sign-in needs an SMS code.

## Design choices

Numbers are not reused; D22 and D26 were about groups, which were removed.

| # | Choice | Why |
|---|---|---|
| D1 | Use the endpoints behind Hive's web app | Hive has no official public API |
| D2 | Take only the Cognito login code from `pyhive-integration`; do refresh, REST and parsing ourselves | In 1.0.11 its synchronous session calls functions that don't exist (`threading.sleep`, `threading.current_task`, `HiveAuth.is_device_registered`) |
| D3 | Pin that library to exactly 1.0.11 | D4 replaces one of its internals, so an upgrade needs checking |
| D4 | Replace the library's login-config fetch | It turns off TLS certificate checks |
| D5 | Synchronous code with a lock around sign-in and token renewal | Streamlit scripts are synchronous and may run in several threads |
| D6 | Never store the password. Store the refresh token and device keys in Windows Credential Manager, split into chunks | Avoids secrets in files; one Windows credential holds only 1,280 characters |
| D7 | Register this computer as a trusted device | Later logins should not need an SMS code |
| D8 | Every Hive failure raises a `HiveError` subclass; invalid input raises `ValueError` before anything is sent | The UI can show a clear message, and a failed change never looks successful |
| D9 | `Thermostat` is an immutable snapshot; call `thermostats()` again after a change | No stale state hidden in the client |
| D10 | Refuse changes to an offline thermostat, and target changes while it is off | Assumed to have no useful effect; revisit if real behaviour differs |
| D11 | Send all values to Hive as strings | Matches the library's request format |
| D12 | Hold `botocore` logging at INFO | At DEBUG it writes refresh tokens and SMS codes to the log (R5) |
| D13 | `.gitignore` covers secret files, logs and captured responses, as a second line of defence | The app itself writes no secrets to files (D6) |
| D14 | The password field is masked, and the password is cleared from the UI and client once used | R5 |
| D15 | Serve on localhost only; `app.py` refuses to run on any other address | Anyone who can open the page can control the heating. Phone access would need its own login |
| D16 | One shared `HiveClient` for all browser tabs | They use the same saved sign-in, and tabs should not renew tokens separately |
| D17 | Ask Hive for data every 60 seconds (while the Thermostats screen is open), after each change sent to Hive, and on Refresh; other clicks reuse the last answer | Current enough, without flooding an unofficial API |
| D18 | A new target needs the Set button; mode changes apply at once | Avoids sending every step while the temperature is adjusted |
| D19 | After each change sent to Hive, wait 1 second, reload, and rebuild the controls from Hive's answer | The controls always show Hive's state, including after a failure |
| D20 | Weekday fills Monday to Friday and Weekend fills Saturday and Sunday of Hive's 7-day schedule | Hive then runs it alone, with the app and PC off |
| D21 | Turning Holiday on writes the room's Holiday periods to all 7 days; turning it off restores Weekday and Weekend (each once sent) | Hive has no separate holiday schedule. Also needs nothing running on the PC |
| D23 | A room without a saved plan starts from its current Hive schedule (Monday, and Saturday for Weekend and Holiday); nothing is sent until saved | A useful starting point |
| D24 | Allow at most 6 temperature changes a day (3 separate periods) | What the user's current Hive schedules use; the true limit is unknown |
| D25 | Compare each schedule in Hive with the saved one, and send only what differs | Shows the real state, makes retrying safe, and reveals changes made in the Hive app |
| D27 | Never change a thermostat's mode when sending a schedule; flag any not in Schedule mode | Manual or Off may be deliberate |
| D28 | Heating past midnight is entered as two periods | Weekday, Weekend and Holiday can differ on the two days |
| D29 | The main schedule is the highest target of any room at each moment | "On" and "off" are only temperatures in Hive, so this is what makes the main one cover every room (R11) |
| D30 | If the main schedule needs more than 6 changes in a day, join the neighbouring periods that add least heat, at the higher temperature | Stays within D24. The boiler may be on slightly longer than needed, never shorter |
| D31 | When sending: widen the main schedule, send the rooms, then trim the main schedule. If the main one can't be updated, don't change the rooms | R11 holds at every step, even if one fails |
| D32 | The main schedule covers what each room has in Hive and also any saved plan that has not reached it | Covers offline rooms, before and after they reconnect |
| D33 | If any room's schedule can't be read, send nothing | The main schedule could otherwise miss that room |
| D34 | Under the main bar, give each room its own bar on the same time axis. Dark means the room sets the main temperature; light means it is heating but another room asks for more | Shows every contributor to each period, and which ones matter (R13). Names would not fit inside the main bar |
| D35 | "All" exists only in the app, with its own saved plan. Saving copies it into each room's plan and discards unsaved room edits | A one-time overwrite, not a link, so later room changes stay until All is saved again (R15) |
| D36 | Saving All leaves each room's holiday switch as it is. All's own switch turns Holiday on or off everywhere, each room using its own Holiday periods | Switching Holiday should not wipe a room's own schedules |
| D37 | When sending, an offline room does not stop the others; a lost connection does | Most rooms still get the change; the rest stay listed and can be sent again |
| D38 | Until first saved, All starts from the main thermostat's schedule in Hive | It should cover every room, and an empty start could turn the heating off everywhere |
| D39 | Holiday switches are saved like other schedule changes, and take effect in Hive only when sent | One rule for everything on the Schedules screen (R16) |
| D40 | Send to Hive sends saved schedules only, not unsaved edits | The editor says when there are unsaved changes |
| D41 | The warning for All is a confirmation naming the rooms, shown before anything is saved | It can still be cancelled, and saving All can't be undone (R17). All's holiday switch doesn't ask, as it overwrites no schedules |
| D42 | A period added between two others, or before the first, is centred in the gap, lasts up to 2 hours (at most a third of the gap) and copies the temperature of the one before (or of the first). No button for gaps under 45 minutes | Valid straight away, and in time order; only the times may need adjusting (R19) |
| D43 | Boost 1H and Boost 2H heat every thermostat to 21° (within its limits), the same starting value as a card's own boost | The buttons ask for no temperature. One value for all means the main thermostat asks for as much as any boosted room |
| D44 | The buttons for all thermostats change the main one first, but last for Off. An offline thermostat does not stop the others; a lost connection does | The boiler is on before the rooms and off after them, and most thermostats still get the change (as D37) |
| D45 | Tint the buttons with a small style rule in `app.py`, using a see-through teal | Streamlit has no theme setting for button backgrounds. See-through suits both light and dark themes, and teal is not used for status or selection. The rule relies on Streamlit's internal names, so check it after an upgrade; if they change, the buttons only lose the tint |

## Known limitations

- Sending replaces the schedules in Hive, including any changed in the Hive app since. Saving All
  replaces every room's saved schedule. There is no undo.
- R11 is about schedules. A room that is boosted, in Manual mode, or given a temporary target can
  ask for heat while the main thermostat is off. This includes a room that the Off button for all
  thermostats could not reach.
- Boost 1H and Boost 2H lower the target of a room that is already set above 21°, until the boost ends.
- The main thermostat also measures its own room. If that room is already at the target, the
  boiler may stay off while another room is still cold, unless Hive's own heat-on-demand applies.
- A schedule changed in the Hive app does not update the main one until Send to Hive is pressed. The
  app lists the main thermostat as not in Hive when it is out of step.
- Unofficial API: Hive can change it without notice.
- Programs running under the same Windows account can read Credential Manager entries.
- Holiday does not switch by date; the user turns it on and off.
- Hot water, Hive's own holiday mode and heat-on-demand are not included; none has been requested.

## Verification

- Offline tests cover the client and the UI, including the buttons for all thermostats (R20).
- The UI was clicked through in Edge with a fake account and made-up rooms: sign-in, SMS
  code, boost, saving a room and All (confirming and cancelling), cancelling changes, Send to Hive,
  and the main thermostat's page.
- With the real account (2026-12-27): sign-in, reading all thermostats, and resuming the saved
  sign-in as a trusted device. Every zone reports that it supports boost.
- With the user's permission (2026-12-27), one valve was sent its own schedule back. Hive
  accepted it (HTTP 200) and the schedule was unchanged. Hive did drop that valve's
  `scheduleOverride` field, previously `False`; the app does not use it.
- **Not yet checked with the real account:** sending a *different* schedule, other changes
  (target, mode, boost, and the buttons for all thermostats), and signing in through the UI.

## Next steps

1. The user saves one room's schedule and sends it, then confirms that room and the main thermostat in the Hive app.
2. Fix anything that behaves differently.
