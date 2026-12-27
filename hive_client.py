"""Read and control Hive (hivehome.com) thermostats.

Hive has no official public API; this uses the same endpoints as its web app.
The Cognito login maths comes from `pyhive-integration`. That library's
synchronous session layer is broken (it calls functions that don't exist), so
token refresh, REST calls and parsing are done here.

    client = HiveClient.restore()               # saved sign-in, or None
    if client is None:
        client = HiveClient()
        if client.login(email, password) is LoginResult.SMS_CODE_REQUIRED:
            client.submit_sms_code(code)

    for t in client.thermostats():
        print(t.name, t.current_temperature, t.target_temperature)
    client.set_target_temperature(t, 20.5)

Every failure raises a HiveError subclass. Run `python hive_client.py` to sign
in and list your thermostats without changing anything.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any

import keyring
import keyring.errors
import requests
from botocore.exceptions import BotoCoreError, ClientError

# Importing the library replaces Python's error handler with one that crashes.
_excepthook = sys.excepthook
from pyhiveapi.api import hive_auth  # noqa: E402
from pyhiveapi.helper import hive_exceptions as lib_errors  # noqa: E402

sys.excepthook = _excepthook

_LOG = logging.getLogger(__name__)

# At DEBUG, botocore logs whole requests, including refresh tokens and SMS codes.
# An explicit level here holds even if the app turns on debug logging globally.
logging.getLogger("botocore").setLevel(logging.INFO)

API_URL = "https://beekeeper-uk.hivehome.com/1.0"
SSO_URL = "https://sso.hivehome.com/"
TIMEOUT_S = 15
REFRESH_MARGIN_S = 300
TEMPERATURE_STEP = 0.5
PRODUCT_TYPES = ("heating", "trvcontrol")  # main thermostats, radiator valves


# --------------------------------------------------------------------- errors


class HiveError(Exception):
    """Base class for every error raised by this module."""


class HiveConnectionError(HiveError):
    """Hive could not be reached, or gave an unusable response."""


class HiveCredentialsError(HiveError):
    """The email address or password was rejected."""


class HiveCodeError(HiveError):
    """The SMS code was wrong or has expired."""


class HiveReauthRequired(HiveError):
    """The saved sign-in is no longer valid; call login() again."""


# --------------------------------------------------------------------- models


class LoginResult(Enum):
    SIGNED_IN = "signed_in"
    SMS_CODE_REQUIRED = "sms_code_required"


class Mode(str, Enum):
    SCHEDULE = "SCHEDULE"
    MANUAL = "MANUAL"
    OFF = "OFF"


@dataclass(frozen=True)
class Thermostat:
    """A snapshot of one heating zone. Temperatures are in Celsius."""

    id: str
    type: str
    name: str
    online: bool
    mode: Mode | None  # during a boost, the mode it will return to
    current_temperature: float | None
    target_temperature: float | None
    min_temperature: float
    max_temperature: float
    is_heating: bool | None
    boost_minutes: int | None  # minutes remaining; None when not boosting
    battery_percent: int | None
    schedule: dict[str, list[dict[str, Any]]] | None = None  # in Hive's own format

    @property
    def is_main(self) -> bool:
        """True for the main thermostat, which controls the boiler."""
        return self.type == "heating"

    @property
    def is_boosting(self) -> bool:
        return self.boost_minutes is not None


# ---------------------------------------------------------------------- login


class _VerifiedHiveApi(hive_auth.HiveApi):
    """The library fetches its login config with TLS checks off; keep them on."""

    def getLoginInfo(self) -> dict[str, str]:  # noqa: N802 (library's name)
        try:
            response = requests.get(SSO_URL, timeout=TIMEOUT_S)
            response.raise_for_status()
        except requests.RequestException as err:
            raise HiveConnectionError("Could not reach Hive's login page.") from err
        found = {
            key: value
            for key, _, value in re.findall(
                r"""window\.(\w+)\s*=\s*(["'])(.*?)\2""", response.text
            )
        }
        try:
            pool = found["HiveSSOPoolId"]
            client_id = found["HiveSSOPublicCognitoClientId"]
        except KeyError as err:
            raise HiveConnectionError(
                "Hive's login page has changed; this module needs updating."
            ) from err
        return {"UPID": pool, "CLIID": client_id, "REGION": pool}


# HiveAuth looks this name up in its own module when constructed.
hive_auth.HiveApi = _VerifiedHiveApi


# -------------------------------------------------------------------- storage


class CredentialStore:
    """Keeps the sign-in in the OS credential store.

    Windows limits one credential to 1,280 characters, which is less than a
    refresh token, so the JSON is split across several entries.
    """

    CHUNK = 1200

    def __init__(self, service: str = "hive-thermostat"):
        self.service = service

    def load(self) -> dict[str, Any] | None:
        count = keyring.get_password(self.service, "count")
        if count is None:
            return None
        parts = [
            keyring.get_password(self.service, f"part{i}") for i in range(int(count))
        ]
        try:
            return json.loads("".join(parts))
        except (TypeError, ValueError):  # missing or mixed-up parts
            _LOG.warning("Saved Hive sign-in is damaged; ignoring it.")
            return None

    def save(self, data: dict[str, Any]) -> None:
        text = json.dumps(data)
        parts = [text[i : i + self.CHUNK] for i in range(0, len(text), self.CHUNK)]
        self.clear()
        for i, part in enumerate(parts):
            keyring.set_password(self.service, f"part{i}", part)
        keyring.set_password(self.service, "count", str(len(parts)))

    def clear(self) -> None:
        count = keyring.get_password(self.service, "count")
        if count is None:
            return
        for name in ["count", *(f"part{i}" for i in range(int(count)))]:
            try:
                keyring.delete_password(self.service, name)
            except keyring.errors.PasswordDeleteError:
                pass


# --------------------------------------------------------------------- client


class HiveClient:
    """A signed-in connection to one Hive account. Safe to share by threads."""

    def __init__(self, store: CredentialStore | None = None):
        self._store = store or CredentialStore()
        self._http = requests.Session()
        self._lock = threading.RLock()
        self._auth: hive_auth.HiveAuth | None = None
        self._challenge: dict[str, Any] | None = None
        self._id_token: str | None = None
        self._refresh_token: str | None = None
        self._expires_at = 0.0

    # -- signing in

    @classmethod
    def restore(cls, store: CredentialStore | None = None) -> HiveClient | None:
        """Resume the saved sign-in, or return None if a login is needed.

        Raises HiveConnectionError if Hive is unreachable, in which case the
        saved sign-in may still be good.
        """
        client = cls(store)
        saved = client._store.load()
        if not saved or not saved.get("refresh_token"):
            return None
        client._auth = client._new_auth(saved["username"], "", saved.get("device"))
        client._refresh_token = saved["refresh_token"]
        try:
            client._refresh()
        except HiveReauthRequired:
            return None
        return client

    @property
    def is_signed_in(self) -> bool:
        return self._id_token is not None

    @property
    def awaiting_sms_code(self) -> bool:
        """True while submit_sms_code() can be called, including after a typo."""
        return self._challenge is not None

    def login(self, username: str, password: str) -> LoginResult:
        """Sign in. Hive texts a code unless this computer is already trusted."""
        username = username.strip()
        with self._lock:
            self._challenge = None
            saved = self._store.load() or {}
            device = saved.get("device") if saved.get("username") == username else None
            try:
                result = self._password_login(username, password, device)
            except lib_errors.HiveInvalidDeviceAuthentication:
                # Hive has forgotten this computer: sign in as a new one.
                result = self._password_login(username, password, None)
            self._auth.password = ""  # not needed again; don't keep it in memory

            if result.get("ChallengeName") == "SMS_MFA":
                self._challenge = result
                return LoginResult.SMS_CODE_REQUIRED
            self._finish_login(result)
            return LoginResult.SIGNED_IN

    def submit_sms_code(self, code: str) -> None:
        """Finish a login that returned SMS_CODE_REQUIRED."""
        with self._lock:
            if self._auth is None or self._challenge is None:
                raise HiveError("No sign-in is waiting for a code.")
            try:
                result = self._auth.sms_2fa(code.strip(), self._challenge)
            except lib_errors.HiveInvalid2FACode as err:
                raise HiveCodeError("That code was not accepted.") from err
            except (lib_errors.HiveApiError, BotoCoreError) as err:
                raise HiveConnectionError("Could not reach Hive.") from err
            if not result:  # the library swallows other errors, such as expiry
                self._challenge = None
                raise HiveCodeError("That code has expired. Sign in again.")
            self._challenge = None
            self._finish_login(result)

    def cancel_login(self) -> None:
        """Abandon a login that is waiting for an SMS code."""
        with self._lock:
            self._challenge = None

    def sign_out(self) -> None:
        """Forget the sign-in on this computer."""
        with self._lock:
            self._store.clear()
            self._auth = self._challenge = None
            self._id_token = self._refresh_token = None
            self._expires_at = 0.0

    def _new_auth(
        self, username: str, password: str, device: list[str] | None
    ) -> hive_auth.HiveAuth:
        group_key, key, device_password = device or (None, None, None)
        return hive_auth.HiveAuth(
            username,
            password,
            device_group_key=group_key,
            device_key=key,
            device_password=device_password,
        )

    def _password_login(
        self, username: str, password: str, device: list[str] | None
    ) -> dict[str, Any]:
        self._auth = self._new_auth(username, password, device)
        try:
            result = self._auth.login()
            if result and result.get("ChallengeName") == "DEVICE_SRP_AUTH":
                try:
                    result = self._auth.device_login()
                except (ClientError, lib_errors.HiveReauthRequired) as err:
                    raise lib_errors.HiveInvalidDeviceAuthentication from err
        except (lib_errors.HiveInvalidUsername, lib_errors.HiveInvalidPassword) as err:
            raise HiveCredentialsError("Wrong email address or password.") from err
        except (lib_errors.HiveApiError, BotoCoreError) as err:
            raise HiveConnectionError("Could not reach Hive.") from err
        except (TypeError, NotImplementedError) as err:
            # The library drops unexpected Cognito errors, then trips over None.
            raise HiveError("Hive refused the sign-in. Try again later.") from err
        if not result:
            raise HiveError("Hive refused the sign-in. Try again later.")
        if "AuthenticationResult" not in result and (
            result.get("ChallengeName") != "SMS_MFA"
        ):
            raise HiveError(
                f"Hive asked for an unsupported step: {result.get('ChallengeName')}"
            )
        return result

    def _finish_login(self, result: dict[str, Any]) -> None:
        tokens = result["AuthenticationResult"]
        self._accept_tokens(tokens)
        new_device = tokens.get("NewDeviceMetadata")
        if new_device:
            self._auth.access_token = tokens["AccessToken"]
            self._auth.device_group_key = new_device["DeviceGroupKey"]
            self._auth.device_key = new_device["DeviceKey"]
            try:
                self._auth.device_registration("Hive Streamlit app")
            except (ClientError, BotoCoreError, lib_errors.HiveApiError):
                # Still signed in, but the next login will need an SMS code.
                self._auth.device_password = None
                _LOG.warning("Could not register as a trusted device.", exc_info=True)
        self._save()

    # -- tokens

    def _accept_tokens(self, tokens: dict[str, Any]) -> None:
        self._id_token = tokens["IdToken"]
        self._refresh_token = tokens.get("RefreshToken") or self._refresh_token
        self._expires_at = time.time() + tokens.get("ExpiresIn", 3600)

    def _save(self) -> None:
        device = list(self._auth.get_device_data())
        self._store.save(
            {
                "username": self._auth.username,
                "refresh_token": self._refresh_token,
                "device": device if all(device) else None,
            }
        )

    def _refresh(self) -> None:
        params = {"REFRESH_TOKEN": self._refresh_token}
        if self._auth.device_key:
            params["DEVICE_KEY"] = self._auth.device_key
        try:
            result = self._auth.client.initiate_auth(
                ClientId=self._auth.data["CLIID"],
                AuthFlow="REFRESH_TOKEN_AUTH",
                AuthParameters=params,
            )
        except ClientError as err:
            if err.response["Error"]["Code"] in (
                "NotAuthorizedException",
                "ResourceNotFoundException",
                "UserNotFoundException",
            ):
                self._id_token = None
                raise HiveReauthRequired("Your Hive sign-in has expired.") from err
            raise HiveConnectionError("Hive could not renew the sign-in.") from err
        except BotoCoreError as err:
            raise HiveConnectionError("Could not reach Hive.") from err
        previous = self._refresh_token
        self._accept_tokens(result["AuthenticationResult"])
        if self._refresh_token != previous:
            self._save()

    def _token(self, rejected: str | None = None) -> str:
        """Return a usable token, renewing it if it is old or was `rejected`."""
        with self._lock:
            if self._id_token is None:
                raise HiveReauthRequired("Not signed in to Hive.")
            expiring = time.time() >= self._expires_at - REFRESH_MARGIN_S
            if expiring or self._id_token == rejected:
                self._refresh()
            return self._id_token

    # -- REST

    def _request(self, method: str, path: str, body: dict | None = None) -> Any:
        token = self._token()
        response = self._send(method, path, body, token)
        if response.status_code in (401, 403):
            response = self._send(method, path, body, self._token(rejected=token))
            if response.status_code in (401, 403):
                self._id_token = None
                raise HiveReauthRequired("Hive rejected the sign-in.")
        if not response.ok:
            raise HiveConnectionError(f"Hive returned HTTP {response.status_code}.")
        try:
            return response.json()
        except ValueError as err:
            raise HiveConnectionError("Hive returned an unreadable response.") from err

    def _send(
        self, method: str, path: str, body: dict | None, token: str
    ) -> requests.Response:
        try:
            return self._http.request(
                method,
                API_URL + path,
                json=body,
                headers={"authorization": token, "Accept": "*/*"},
                timeout=TIMEOUT_S,
            )
        except requests.RequestException as err:
            raise HiveConnectionError("Could not reach Hive.") from err

    def _nodes(self) -> dict[str, Any]:
        return self._request("GET", "/nodes/all?products=true&devices=true&actions=true")

    def _set(self, thermostat: Thermostat, **state: Any) -> None:
        # The library sends every simple value as a string, so do the same.
        self._post(thermostat, {key: str(value) for key, value in state.items()})

    def _post(self, thermostat: Thermostat, body: dict[str, Any]) -> None:
        if not thermostat.online:
            raise HiveError(f"{thermostat.name} is offline.")
        self._request("POST", f"/nodes/{thermostat.type}/{thermostat.id}", body)

    # -- thermostats

    def thermostats(self) -> list[Thermostat]:
        """Fetch the current state of every thermostat and radiator valve."""
        return _parse_thermostats(self._nodes())

    # The setters return once Hive accepts the change. Call thermostats() again
    # for the new state; the thermostat itself can take a moment to catch up.

    def set_target_temperature(self, thermostat: Thermostat, celsius: float) -> None:
        """Set the target. In SCHEDULE mode it lasts until the next time slot."""
        if thermostat.mode is Mode.OFF and not thermostat.is_boosting:
            raise HiveError(f"{thermostat.name} is off. Change its mode first.")
        self._set(thermostat, target=_check_temperature(thermostat, celsius))

    def set_mode(self, thermostat: Thermostat, mode: Mode | str) -> None:
        self._set(thermostat, mode=Mode(mode).value)

    def set_schedule(
        self, thermostat: Thermostat, week: dict[str, list[dict[str, Any]]]
    ) -> None:
        """Replace the 7-day schedule. It only takes effect in SCHEDULE mode.

        `week` maps "monday".."sunday" to the day's changes, for example
        [{"start": 390, "value": {"target": 20}}], with start in minutes.
        """
        for slots in week.values():
            for slot in slots:
                _check_temperature(thermostat, slot["value"]["target"])
        self._post(thermostat, {"schedule": week})

    def start_boost(self, thermostat: Thermostat, minutes: int, celsius: float) -> None:
        """Heat to `celsius` for `minutes`, then return to the previous mode."""
        if int(minutes) != minutes or minutes < 1:
            raise ValueError("Boost must be a whole number of minutes, at least 1.")
        target = _check_temperature(thermostat, celsius)
        self._set(thermostat, mode="BOOST", boost=int(minutes), target=target)

    def cancel_boost(self, thermostat: Thermostat) -> None:
        """End a boost early, restoring the previous mode and target."""
        nodes = self._nodes()  # fresh, so we restore what Hive has now
        product = next(
            (p for p in nodes.get("products", []) if p.get("id") == thermostat.id), None
        )
        if product is None:
            raise HiveError(f"{thermostat.name} is no longer on this account.")
        if product.get("state", {}).get("mode") != "BOOST":
            return
        previous = product.get("props", {}).get("previous") or {}
        mode = previous.get("mode") or Mode.SCHEDULE.value
        state = {"mode": mode}
        if mode != Mode.SCHEDULE.value:
            state["target"] = previous.get("target", 7)  # 7C is frost protection
        self._set(thermostat, **state)


# -------------------------------------------------------------------- parsing


def _check_temperature(thermostat: Thermostat, celsius: float) -> float:
    low, high = thermostat.min_temperature, thermostat.max_temperature
    if not low <= celsius <= high:
        raise ValueError(f"Temperature must be between {low:g} and {high:g}.")
    if celsius % TEMPERATURE_STEP:
        raise ValueError(f"Temperature must be in steps of {TEMPERATURE_STEP}.")
    return float(celsius)


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_thermostats(nodes: dict[str, Any]) -> list[Thermostat]:
    devices = nodes.get("devices") or []
    return [
        _parse_thermostat(product, _find_device(product, devices))
        for product in nodes.get("products") or []
        if product.get("type") in PRODUCT_TYPES
    ]


def _find_device(product: dict, devices: list[dict]) -> dict:
    """Find the physical device behind a product: it has the name and battery."""
    props = product.get("props", {})
    if product["type"] == "trvcontrol":
        valves = props.get("trvs") or []
        matches = [d for d in devices if valves and d.get("id") == valves[0]]
    else:
        zone = props.get("zone")
        matches = [
            d
            for d in devices
            if zone
            and d.get("type") == "thermostatui"
            and d.get("props", {}).get("zone") == zone
        ]
    return matches[0] if matches else {}


def _parse_thermostat(product: dict, device: dict) -> Thermostat:
    state, props = product.get("state", {}), product.get("props", {})
    device_props = device.get("props", {})

    raw_mode, boost = state.get("mode"), None
    if raw_mode == "BOOST":
        raw_mode = (props.get("previous") or {}).get("mode")
        boost = int(_number(state.get("boost")) or 0)

    target = _number(state.get("target"))
    if target is None:
        target = _number(state.get("heat"))
    name = (device.get("state", {}).get("name") or state.get("name") or "").strip()
    battery = _number(device_props.get("battery"))

    return Thermostat(
        id=product["id"],
        type=product["type"],
        name=name if name and name != "Receiver" else "Heating",
        online=bool(device_props.get("online", props.get("online", False))),
        mode=Mode(raw_mode) if raw_mode in Mode.__members__ else None,
        current_temperature=_number(props.get("temperature")),
        target_temperature=target,
        min_temperature=_number(props.get("minHeat")) or 5.0,
        max_temperature=_number(props.get("maxHeat")) or 32.0,
        is_heating=props.get("working"),
        boost_minutes=boost,
        battery_percent=None if battery is None else int(battery),
        schedule=state.get("schedule"),
    )


# ----------------------------------------------------------------------- demo


def _main() -> None:
    from getpass import getpass

    client = HiveClient.restore()
    if client is None:
        client = HiveClient()
        client.login(input("Hive email: "), getpass("Hive password: "))
        while client.awaiting_sms_code:
            try:
                client.submit_sms_code(input("Code from SMS: "))
            except HiveCodeError as err:
                if not client.awaiting_sms_code:
                    raise
                print(err)
    for thermostat in client.thermostats():
        print(thermostat)


if __name__ == "__main__":
    try:
        _main()
    except HiveError as error:
        raise SystemExit(f"{type(error).__name__}: {error}") from error
