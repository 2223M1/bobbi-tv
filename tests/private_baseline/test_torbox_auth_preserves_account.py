"""An unsuccessful QR replacement must leave the working TorBox account usable."""
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from urllib.parse import urlsplit

import pytest
import requests

from lib.services.debrid import auth


ACCOUNT_A = dict(torbox_token="synthetic-key-a", torbox_user="a@example.invalid", torbox_enabled="true")


@pytest.fixture
def login(monkeypatch):
    # Never contact a cloud service or Kodi profile during this regression.
    original_request = requests.Session.request
    def only_synthetic_provider(session, method, url, *args, **kwargs):
        if urlsplit(url).hostname != "127.0.0.1":
            pytest.fail("Unexpected remote request")
        return original_request(session, method, url, *args, **kwargs)
    monkeypatch.setattr(requests.Session, "request", only_synthetic_provider)
    settings = dict(ACCOUNT_A)
    writes, messages, events = [], [], []
    dialog = SimpleNamespace(iscanceled=False, close_dialog=lambda: events.append("close"),
        setup=lambda *a: None, show_dialog=lambda: None,
        update_progress=lambda *a: events.append("completed"))
    monkeypatch.setattr(auth, "QRProgressDialog", lambda *a: dialog)
    monkeypatch.setattr(auth, "make_qrcode", lambda *a: "synthetic-qr")
    monkeypatch.setattr(auth, "copy2clip", lambda *a: None)
    monkeypatch.setattr(auth, "ksleep", lambda *a: None)
    monkeypatch.setattr(auth, "translation", lambda number: "Error: %s" if number == 90547 else str(number))
    monkeypatch.setattr(auth, "dialog_ok", lambda *a: messages.append(a))

    def save(key, value):
        writes.append((key, value))
        settings[key] = value
        events.append("save")
    monkeypatch.setattr(auth, "set_setting", save)

    class Client:
        token = ACCOUNT_A["torbox_token"]
        headers = {"Authorization": "Bearer " + token}
        authorize_calls = 0
        user_calls = 0
        cancel_at = None
        candidate_token = "synthetic-key-b"
        user_response = {"success": True, "data": {"email": "b@example.invalid"}}
        user_error = None

        def get_device_code(self):
            return {"success": True, "data": {"interval": 0, "expires_in": 600,
                "device_code": "synthetic-device", "code": "fixture", "verification_url": "https://example.invalid/qr"}}

        def authorize(self, device_code):
            self.authorize_calls += 1
            if self.cancel_at == "exchange":
                dialog.iscanceled = True
            return {"token": self.candidate_token}

        def initialize_headers(self):
            self.headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}

        def get_user(self):
            self.user_calls += 1
            events.append("verify")
            if self.cancel_at == "identity":
                dialog.iscanceled = True
            if self.user_error:
                raise self.user_error
            return self.user_response

        def working_account(self):
            return "A" if self.token == "synthetic-key-a" else "B"

    return SimpleNamespace(client=Client(), dialog=dialog, settings=settings, writes=writes,
        messages=messages, events=events)


def assert_account_a(login):
    assert login.settings == ACCOUNT_A
    assert login.writes == []
    assert login.client.working_account() == "A"
    assert login.client.headers == {"Authorization": "Bearer synthetic-key-a"}
    assert "completed" not in login.events


@pytest.mark.parametrize("response", [
    {"success": False, "data": {}}, None, [],
    {"success": True, "data": None},
    {"success": True, "data": {"email": None}},
    {"success": True, "data": {}},
    {"success": True, "data": {"email": ""}},
    {"success": True, "data": {"email": " \t "}},
    {"success": True, "data": {"email": "\u200b"}},
    {"success": True, "data": {"email": "b@example.invalid\nprivate"}},
    {"success": True, "data": {"id": True}},
    {"success": True, "data": {"id": "42"}},
    {"success": True, "data": {"user_id": 42}},
])
def test_failed_identity_b_keeps_working_account_a(login, response):
    login.client.user_response = response
    auth.run_torbox_auth(login.client)
    assert_account_a(login)
    assert login.client.user_calls == 1
    assert login.messages


def test_identity_exception_keeps_a_and_does_not_show_candidate_key(login):
    login.client.user_error = RuntimeError("synthetic-key-b private server diagnostic")
    auth.run_torbox_auth(login.client)
    assert_account_a(login)
    assert login.messages
    assert "synthetic-key-b" not in repr(login.messages)


@pytest.mark.parametrize("token", [None, "", " \t\r\n ", 0, 42, True, [], {}, ["synthetic-key-b"]])
def test_invalid_candidate_is_rejected_before_identity_request(login, token):
    login.client.candidate_token = token
    auth.run_torbox_auth(login.client)
    assert_account_a(login)
    assert login.client.user_calls == 0
    assert login.messages


@pytest.mark.parametrize("identity, label", [
    ({"email": " b@example.invalid "}, "b@example.invalid"),
    ({"id": 42}, "TorBox #42"),
    ({"id": 42, "email": None}, "TorBox #42"),
    ({"id": 42, "email": " \t "}, "TorBox #42"),
    ({"id": 42, "email": "\u200b"}, "TorBox #42"),
    ({"id": 42, "email": 123}, "TorBox #42"),
    ({"id": 42, "email": "b@example.invalid"}, "b@example.invalid"),
])
def test_verified_email_or_official_integer_id_identifies_b(login, identity, label):
    login.client.user_response = {"success": True, "data": identity}
    auth.run_torbox_auth(login.client)
    assert login.settings == dict(torbox_token="synthetic-key-b", torbox_user=label, torbox_enabled="true")
    assert login.events.index("verify") < login.events.index("save")
    assert "completed" in login.events


@pytest.mark.parametrize("cancel_at", ["before-poll", "exchange", "identity"])
def test_cancel_before_commit_does_not_replace_a(login, cancel_at):
    login.client.cancel_at = cancel_at
    login.dialog.iscanceled = cancel_at == "before-poll"
    auth.run_torbox_auth(login.client)
    assert_account_a(login)
    assert login.client.authorize_calls == (0 if cancel_at == "before-poll" else 1)
    assert login.client.user_calls == (1 if cancel_at == "identity" else 0)
    assert login.messages == []


def test_successful_b_is_saved_only_after_user_verification(login):
    auth.run_torbox_auth(login.client)
    assert login.settings == dict(torbox_token="synthetic-key-b", torbox_user="b@example.invalid", torbox_enabled="true")
    assert login.client.working_account() == "B"
    assert login.client.headers == {"Authorization": "Bearer synthetic-key-b"}
    assert login.events.index("verify") < login.events.index("save")
    assert "completed" in login.events
    assert login.client.user_calls == 1


@pytest.mark.parametrize("failure", ["rejected", "http-error", "cancel", "empty-identity", "empty-token"])
def test_actual_client_a_failed_b_a_with_synthetic_provider(login, monkeypatch, failure):
    from lib.api.debrid.torbox import Torbox

    account_checks = []
    mutations = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_json(self, status, value):
            raw = json.dumps(value).encode("utf8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if urlsplit(self.path).path == "/user/auth/device/start":
                self.send_json(200, login.client.get_device_code())
                return
            if self.path != "/user/me":
                self.send_json(404, {})
                return
            account = "A" if self.headers.get("Authorization") == "Bearer synthetic-key-a" else "B"
            account_checks.append(account)
            if account == "B":
                # Verification must run before any settings replacement.
                mutations.append(dict(login.settings) != ACCOUNT_A)
                if failure == "rejected":
                    self.send_json(200, {"success": False, "error": "BAD_TOKEN", "data": None})
                    return
                if failure == "http-error":
                    self.send_json(503, {"success": False, "error": "DATABASE_ERROR", "data": None})
                    return
                if failure == "empty-identity":
                    self.send_json(200, {"success": True, "data": {}})
                    return
                login.dialog.iscanceled = True
            self.send_json(200, {"success": True, "data": {"email": account.lower() + "@example.invalid"}})

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if self.path == "/user/auth/device/token":
                self.send_json(200, {"success": True, "data": {"access_token":
                    None if failure == "empty-token" else "synthetic-key-b"}})
            else:
                self.send_json(404, {})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(Torbox, "BASE_URL", "http://127.0.0.1:%s" % server.server_port)
    client = Torbox(ACCOUNT_A["torbox_token"])
    client.session.trust_env = False
    try:
        assert client.get_user()["data"]["email"] == ACCOUNT_A["torbox_user"]
        auth.run_torbox_auth(client)
        assert login.settings == ACCOUNT_A
        assert login.writes == []
        assert client.token == ACCOUNT_A["torbox_token"]
        assert client.get_user()["data"]["email"] == ACCOUNT_A["torbox_user"]
        assert account_checks == (["A", "A"] if failure == "empty-token" else ["A", "B", "A"])
        assert mutations == ([] if failure == "empty-token" else [False])
        assert "completed" not in login.events
        print(json.dumps(dict(synthetic_provider=failure, account_checks=account_checks,
            settings_unchanged=True, writes=0, remote_requests=0)))
    finally:
        client.session.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
