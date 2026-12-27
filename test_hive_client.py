"""Offline tests: Cognito, the REST API and the credential store are all faked."""

import json
import time

import pytest
import requests
from botocore.exceptions import ClientError, EndpointConnectionError

import hive_client as hc
from hive_client import HiveClient, LoginResult, Mode
from pyhiveapi.helper import hive_exceptions as lib_errors

SMS = {"ChallengeName": "SMS_MFA", "Session": "s"}


def tokens(name="id1", **extra):
    return {
        "AuthenticationResult": {
            "IdToken": name, "AccessToken": "acc", "ExpiresIn": 3600, **extra
        }
    }  # fmt: skip


def signed_in(**extra):
    return tokens(RefreshToken="r1", **extra)


NEW_DEVICE = {"NewDeviceMetadata": {"DeviceGroupKey": "g", "DeviceKey": "k"}}


def client_error(code):
    return ClientError({"Error": {"Code": code, "Message": ""}}, "op")


class MemoryStore:
    def __init__(self, data=None):
        self.data = data

    def load(self):
        return self.data

    def save(self, data):
        self.data = json.loads(json.dumps(data))

    def clear(self):
        self.data = None


class FakeAuth:
    """Stands in for the library's HiveAuth. Outcomes are set per test."""

    logins, device, sms, refreshes = [], None, None, []
    created = []

    def __init__(self, username, password, device_group_key, device_key, device_password):
        self.username, self.password = username, password
        self.device_group_key, self.device_key = device_group_key, device_key
        self.device_password = device_password
        self.data = {"CLIID": "cid"}
        self.client = self
        self.refresh_params = []
        FakeAuth.created.append(self)

    @staticmethod
    def _play(outcome):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def login(self):
        return self._play(FakeAuth.logins.pop(0))

    def device_login(self):
        return self._play(FakeAuth.device)

    def sms_2fa(self, code, challenge):
        assert challenge == SMS
        return self._play(FakeAuth.sms)

    def device_registration(self, name):
        assert (self.device_group_key, self.device_key) == ("g", "k")
        self.device_password = "dp"

    def get_device_data(self):
        return self.device_group_key, self.device_key, self.device_password

    def initiate_auth(self, ClientId, AuthFlow, AuthParameters):
        self.refresh_params.append(AuthParameters)
        return self._play(FakeAuth.refreshes.pop(0))


@pytest.fixture(autouse=True)
def fake_auth(monkeypatch):
    monkeypatch.setattr(hc.hive_auth, "HiveAuth", FakeAuth)
    FakeAuth.logins, FakeAuth.refreshes, FakeAuth.created = [], [], []
    FakeAuth.device = FakeAuth.sms = None


NODES = {
    "devices": [
        {"id": "trv1", "type": "trv", "state": {"name": "Bedroom"},
         "props": {"online": True, "battery": 80, "zone": "z1"}},
        {"id": "ui1", "type": "thermostatui", "state": {"name": "Hallway"},
         "props": {"online": True, "battery": 60, "zone": "z1"}},
    ],
    "products": [
        {"id": "h1", "type": "heating", "state": {"mode": "SCHEDULE", "target": 19.5},
         "props": {"zone": "z1", "temperature": 18.24, "working": True}},
        {"id": "t1", "type": "trvcontrol",
         "state": {"mode": "BOOST", "boost": 25, "target": 22},
         "props": {"trvs": ["trv1"], "temperature": 20,
                   "previous": {"mode": "MANUAL", "target": 17}}},
        {"id": "w1", "type": "hotwater", "state": {"mode": "OFF"}, "props": {}},
    ],
}  # fmt: skip


class FakeHttp:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def request(self, method, url, json, headers, timeout):
        self.calls.append((method, url, json, headers["authorization"]))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        response = requests.Response()
        response.status_code, body = item
        response._content = body if isinstance(body, bytes) else _dumps(body)
        return response


def _dumps(value):
    return json.dumps(value).encode()


def online(*responses):
    client = HiveClient(MemoryStore())
    FakeAuth.logins.append(signed_in())
    client.login("me", "pw")
    client._http = FakeHttp(*responses)
    return client


def snapshot():
    return hc._parse_thermostats(json.loads(json.dumps(NODES)))


# ---- login


def test_sms_login_registers_device_and_never_saves_password():
    store = MemoryStore()
    client = HiveClient(store)
    FakeAuth.logins, FakeAuth.sms = [SMS], signed_in(**NEW_DEVICE)
    assert client.login(" me ", "hunter2") is LoginResult.SMS_CODE_REQUIRED
    assert not client.is_signed_in and store.data is None
    client.submit_sms_code("123456")
    assert client.is_signed_in
    assert store.data == {
        "username": "me", "refresh_token": "r1", "device": ["g", "k", "dp"]
    }  # fmt: skip


def test_wrong_code_can_be_retried():
    client = HiveClient(MemoryStore())
    FakeAuth.logins, FakeAuth.sms = [SMS], lib_errors.HiveInvalid2FACode()
    client.login("me", "pw")
    with pytest.raises(hc.HiveCodeError):
        client.submit_sms_code("0")
    assert client.awaiting_sms_code
    FakeAuth.sms = signed_in()
    client.submit_sms_code("1")
    assert client.is_signed_in


def test_expired_code():
    client = HiveClient(MemoryStore())
    FakeAuth.logins, FakeAuth.sms = [SMS], None
    client.login("me", "pw")
    with pytest.raises(hc.HiveCodeError, match="expired"):
        client.submit_sms_code("0")
    assert not client.awaiting_sms_code


def test_trusted_device_skips_sms():
    store = MemoryStore({"username": "me", "refresh_token": "x", "device": list("gkp")})
    client = HiveClient(store)
    FakeAuth.logins = [{"ChallengeName": "DEVICE_SRP_AUTH"}]
    FakeAuth.device = signed_in()
    assert client.login("me", "pw") is LoginResult.SIGNED_IN
    assert store.data["device"] == list("gkp")


@pytest.mark.parametrize("where", ["login", "device_login"])
def test_forgotten_device_falls_back_to_sms(where):
    store = MemoryStore({"username": "me", "refresh_token": "x", "device": list("gkp")})
    if where == "login":
        first = lib_errors.HiveInvalidDeviceAuthentication()
    else:
        first = {"ChallengeName": "DEVICE_SRP_AUTH"}
        FakeAuth.device = client_error("NotAuthorizedException")
    FakeAuth.logins = [first, SMS]
    assert HiveClient(store).login("me", "pw") is LoginResult.SMS_CODE_REQUIRED
    assert FakeAuth.created[-1].device_key is None


def test_other_users_device_is_not_reused():
    store = MemoryStore({"username": "them", "refresh_token": "x", "device": list("gkp")})
    FakeAuth.logins = [SMS]
    HiveClient(store).login("me", "pw")
    assert FakeAuth.created[-1].device_key is None


@pytest.mark.parametrize(
    "outcome, expected",
    [
        (lib_errors.HiveInvalidPassword(), hc.HiveCredentialsError),
        (lib_errors.HiveInvalidUsername(), hc.HiveCredentialsError),
        (lib_errors.HiveApiError(), hc.HiveConnectionError),
        (EndpointConnectionError(endpoint_url="x"), hc.HiveConnectionError),
        (TypeError(), hc.HiveError),
        (None, hc.HiveError),
        ({"ChallengeName": "SOFTWARE_TOKEN_MFA"}, hc.HiveError),
    ],
)
def test_login_errors(outcome, expected):
    FakeAuth.logins = [outcome]
    with pytest.raises(expected):
        HiveClient(MemoryStore()).login("me", "pw")


# ---- restore and refresh


def test_restore():
    assert HiveClient.restore(MemoryStore()) is None
    saved = {"username": "me", "refresh_token": "r0", "device": list("gkp")}
    store = MemoryStore(saved)
    FakeAuth.refreshes = [tokens(RefreshToken="r9")]
    client = HiveClient.restore(store)
    assert client.is_signed_in
    assert FakeAuth.created[-1].refresh_params == [
        {"REFRESH_TOKEN": "r0", "DEVICE_KEY": "k"}
    ]
    assert store.data["refresh_token"] == "r9"  # rotated token is saved


def test_restore_when_expired_or_offline():
    store = MemoryStore({"username": "me", "refresh_token": "r0", "device": list("gkp")})
    FakeAuth.refreshes = [client_error("NotAuthorizedException")]
    assert HiveClient.restore(store) is None
    assert store.data["device"] == list("gkp")  # still trusted: no SMS next time
    FakeAuth.refreshes = [EndpointConnectionError(endpoint_url="x")]
    with pytest.raises(hc.HiveConnectionError):
        HiveClient.restore(store)


def test_old_token_is_renewed_before_use():
    client = online((200, NODES))
    client._expires_at = time.time() + 10
    FakeAuth.refreshes = [tokens("id2")]
    client.thermostats()
    assert client._http.calls[0][3] == "id2"
    assert client._refresh_token == "r1"


def test_rejected_token_is_renewed_once():
    client = online((401, {}), (200, NODES))
    FakeAuth.refreshes = [tokens("id2")]
    assert len(client.thermostats()) == 2
    assert [c[3] for c in client._http.calls] == ["id1", "id2"]

    client = online((401, {}), (401, {}))
    FakeAuth.refreshes = [tokens("id2")]
    with pytest.raises(hc.HiveReauthRequired):
        client.thermostats()


@pytest.mark.parametrize(
    "response", [(500, {}), (200, b"<html>"), requests.ConnectionError()]
)
def test_bad_responses(response):
    with pytest.raises(hc.HiveConnectionError):
        online(response).thermostats()


def test_not_signed_in():
    with pytest.raises(hc.HiveReauthRequired):
        HiveClient(MemoryStore()).thermostats()


# ---- thermostats


def test_parsing():
    hall, bed = snapshot()
    assert (hall.name, hall.mode, hall.battery_percent) == ("Hallway", Mode.SCHEDULE, 60)
    assert (hall.current_temperature, hall.target_temperature) == (18.24, 19.5)
    assert hall.is_heating and hall.online and not hall.is_boosting
    assert (hall.min_temperature, hall.max_temperature) == (5, 32)
    assert (bed.name, bed.mode, bed.boost_minutes) == ("Bedroom", Mode.MANUAL, 25)


def test_parsing_survives_missing_data():
    (t,) = hc._parse_thermostats({"products": [{"id": "x", "type": "heating"}]})
    assert (t.name, t.online, t.mode, t.current_temperature) == ("Heating", False, None, None)


def test_setters_send_the_right_request():
    hall, bed = snapshot()
    ok = (200, {})
    client = online(ok, ok, ok, (200, NODES), ok, (200, NODES))
    client.set_target_temperature(hall, 20.5)
    client.set_mode(hall, "MANUAL")
    client.start_boost(hall, 30, 22)
    client.cancel_boost(bed)
    client.cancel_boost(hall)  # not boosting: must not write
    posts = [(url.split("/1.0")[1], body) for m, url, body, _ in client._http.calls if m == "POST"]
    assert posts == [
        ("/nodes/heating/h1", {"target": "20.5"}),
        ("/nodes/heating/h1", {"mode": "MANUAL"}),
        ("/nodes/heating/h1", {"mode": "BOOST", "boost": "30", "target": "22.0"}),
        ("/nodes/trvcontrol/t1", {"mode": "MANUAL", "target": "17"}),
    ]


def test_invalid_changes_are_never_sent():
    from dataclasses import replace

    hall, _ = snapshot()
    client = online()  # any request would fail: no responses queued
    for bad in (4.5, 32.5, 20.3, float("nan")):
        with pytest.raises(ValueError):
            client.set_target_temperature(hall, bad)
    for minutes in (0, -5, 1.5):
        with pytest.raises(ValueError):
            client.start_boost(hall, minutes, 20)
    with pytest.raises(ValueError):
        client.set_mode(hall, "PARTY")
    with pytest.raises(hc.HiveError, match="offline"):
        client.set_mode(replace(hall, online=False), Mode.OFF)
    with pytest.raises(hc.HiveError, match="off"):
        client.set_target_temperature(replace(hall, mode=Mode.OFF), 20)
    assert client._http.calls == []


def test_set_schedule_sends_the_week_as_is():
    hall, _ = snapshot()
    client = online((200, {}))
    week = {"monday": [{"start": 390, "value": {"target": 20.0}}]}
    client.set_schedule(hall, week)
    assert client._http.calls[0][2] == {"schedule": week}
    with pytest.raises(ValueError):
        client.set_schedule(hall, {"monday": [{"start": 0, "value": {"target": 90}}]})
    assert len(client._http.calls) == 1


# ---- secrets


def test_debug_logging_does_not_expose_tokens(caplog):
    import boto3
    from botocore.stub import Stubber

    caplog.set_level("DEBUG")  # root logger, as an app would
    client = online()
    boto = boto3.client(
        "cognito-idp", "eu-west-1", aws_access_key_id="x", aws_secret_access_key="x"
    )
    client._auth.client = boto
    client._refresh_token = "SECRET-REFRESH"
    with Stubber(boto) as stub:
        stub.add_response("initiate_auth", tokens("SECRET-ID"))
        client._refresh()
    client._http = FakeHttp((200, NODES))
    client.thermostats()
    assert "SECRET" not in caplog.text
    assert "SECRET" not in repr(client)
    assert not hc.logging.getLogger("botocore.endpoint").isEnabledFor(hc.logging.DEBUG)


# ---- credential store


def test_store_splits_long_values(monkeypatch):
    vault = {}
    monkeypatch.setattr(hc.keyring, "get_password", lambda s, n: vault.get((s, n)))
    monkeypatch.setattr(hc.keyring, "set_password", lambda s, n, v: vault.update({(s, n): v}))

    def delete(service, name):
        if vault.pop((service, name), None) is None:
            raise hc.keyring.errors.PasswordDeleteError

    monkeypatch.setattr(hc.keyring, "delete_password", delete)
    store = hc.CredentialStore("test")
    store.save({"refresh_token": "x" * 5000})
    assert max(map(len, vault.values())) <= 1200
    assert store.load() == {"refresh_token": "x" * 5000}
    store.save({"a": 1})
    assert store.load() == {"a": 1} and len(vault) == 2  # no leftovers
    del vault[("test", "part0")]
    assert store.load() is None
    store.save({"a": 1})  # recovers from the damage
    store.clear()
    assert vault == {}
