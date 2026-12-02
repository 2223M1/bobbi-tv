"""Replacement QR logins verify a candidate before changing a working account.

All credentials are synthetic. Network calls are restricted to a local HTTP fixture.
Offcloud's current OAuth identity contract is not publicly verified and is unchanged.
"""
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit
import json

import pytest
import requests

from lib.services.debrid import auth


PROVIDERS = {
    "realdebrid": ("real_debrid_token", "real_debrid_user", "real_debid_authorized"),
    "alldebrid": ("alldebrid_token", "alldebrid_user", "alldebrid_authorized"),
    "premiumize": ("premiumize_token", "premiumize_user", "premiumize_authorized"),
}


@pytest.fixture(params=PROVIDERS)
def login(request, monkeypatch):
    original_request = requests.Session.request

    def local_only(session, method, url, *args, **kwargs):
        if urlsplit(url).hostname != "127.0.0.1":
            pytest.fail("Unexpected remote request")
        session.trust_env = False
        return original_request(session, method, url, *args, **kwargs)

    monkeypatch.setattr(requests.Session, "request", local_only)
    provider = request.param
    token_key, user_key, enabled_key = PROVIDERS[provider]
    account_a = {token_key: "synthetic-key-a", user_key: "account-a", enabled_key: "true"}
    settings = dict(account_a)
    writes, messages, events = [], [], []
    state = SimpleNamespace(canceled=False, closed=False)

    class QRDialog:
        @property
        def iscanceled(self):
            return state.canceled

        def close_dialog(self):
            state.closed = True

        def setup(self, *args):
            pass

        def show_dialog(self):
            pass

        def update_progress(self, percent, *args):
            if percent == 100:
                events.append("completed")

    progress = SimpleNamespace(
        iscanceled=lambda: state.canceled,
        create=lambda *a: None,
        update=lambda *a: None,
        close=lambda: setattr(state, "closed", True),
    )
    monkeypatch.setattr(auth, "QRProgressDialog", lambda *a: QRDialog())
    monkeypatch.setattr(auth, "progressDialog", progress)
    monkeypatch.setattr(auth, "make_qrcode", lambda *a: "synthetic-qr")
    monkeypatch.setattr(auth, "copy2clip", lambda *a: None)
    monkeypatch.setattr(auth, "ksleep", lambda *a: None)
    monkeypatch.setattr(auth, "translation", lambda n: "Error: %s" if n == 90547 else "%s" if n in (90541, 90542, 90604) else str(n))

    def message(*args):
        messages.append(args)
        if args[0] == "90544":
            events.append("completed")

    def save(key, value):
        writes.append((key, value))
        settings[key] = value
        events.append("save")

    monkeypatch.setattr(auth, "dialog_ok", message)
    monkeypatch.setattr(auth, "set_setting", save)

    class Client:
        def __init__(self):
            self.token = account_a[token_key]
            self.headers = {"Authorization": "Bearer synthetic-key-a", "X-Snapshot": "keep"}
            self.original_headers = self.headers
            self.candidate_token = "synthetic-key-b"
            self.authorize_calls = 0
            self.user_calls = 0
            self.initialized = []
            self.cancel_at = None
            self.user_error = None
            self.header_error = None
            self.pending = 0
            self.identity_response = {
                "realdebrid": {"username": "account-b"},
                "alldebrid": {"user": {"username": "account-b"}},
                "premiumize": {"status": "success", "customer_id": "account-b"},
            }[provider]

        def get_device_code(self):
            return {"interval": 0, "expires_in": 600, "device_code": "synthetic-device",
                    "user_code": "fixture", "direct_verification_url": "https://example.invalid/qr",
                    "verification_uri": "https://example.invalid/qr"}

        def get_ping(self):
            assert self.token == ""
            assert self.headers == {"Authorization": "Bearer "}
            return {"data": {"expires_in": 600, "pin": "fixture", "check": "synthetic-check",
                             "user_url": "https://example.invalid/qr"}}

        def authorize(self, device_code):
            self.authorize_calls += 1
            if self.cancel_at == "exchange":
                state.canceled = True
            return {"token" if provider == "realdebrid" else "access_token": self.candidate_token}

        def poll_auth(self, check_id, user_code):
            assert self.token == ""
            assert self.headers == {"Authorization": "Bearer "}
            self.authorize_calls += 1
            if self.cancel_at == "exchange":
                state.canceled = True
            if self.pending:
                self.pending -= 1
                return {"activated": False}
            return {"activated": True, "apikey": self.candidate_token}

        def initialize_headers(self):
            self.initialized.append(self.token)
            self.headers = {"Authorization": "Bearer " + str(self.token)}
            if self.token == self.candidate_token:
                if self.cancel_at == "initialize":
                    state.canceled = True
                if self.header_error:
                    raise self.header_error

        def identity(self):
            self.user_calls += 1
            events.append("verify")
            assert not state.closed, "Verification needs an open dialog to observe cancellation"
            if self.cancel_at == "identity":
                state.canceled = True
            if self.user_error:
                raise self.user_error
            return self.identity_response

        get_user = identity
        get_user_info = identity
        get_account_info = identity

    return SimpleNamespace(provider=provider, client=Client(), state=state, account_a=account_a,
        settings=settings, writes=writes, messages=messages, events=events, keys=PROVIDERS[provider],
        run=getattr(auth, "run_" + provider + "_auth"))


def assert_account_a(login):
    assert login.settings == login.account_a
    assert login.writes == []
    assert login.client.token == "synthetic-key-a"
    assert login.client.headers is login.client.original_headers
    assert login.client.headers == {"Authorization": "Bearer synthetic-key-a", "X-Snapshot": "keep"}
    assert "synthetic-key-a" not in login.client.initialized
    assert "completed" not in login.events
    assert login.state.closed


@pytest.mark.parametrize("response", [None, [], {}, {"username": None}, {"user": None},
    {"status": "error", "customer_id": "account-b"}])
def test_failed_identity_b_preserves_a(login, response):
    login.client.identity_response = response
    login.run(login.client)
    assert_account_a(login)
    assert login.messages


@pytest.mark.parametrize("label", [None, "", " \t ", 42, True, [], {}, "\u200b", "account-b\nprivate"])
def test_invalid_identity_label_preserves_a(login, label):
    login.client.identity_response = {
        "realdebrid": {"username": label},
        "alldebrid": {"user": {"username": label}},
        "premiumize": {"status": "success", "customer_id": label},
    }[login.provider]
    login.run(login.client)
    assert_account_a(login)
    assert login.messages


@pytest.mark.parametrize("failure", ["user_error", "header_error"])
def test_verification_exception_keeps_a_and_redacts_diagnostics(login, failure):
    setattr(login.client, failure, RuntimeError("synthetic-key-b private server diagnostic"))
    login.run(login.client)
    assert_account_a(login)
    assert login.messages
    assert "synthetic-key-b" not in repr(login.messages)
    assert "private server diagnostic" not in repr(login.messages)


@pytest.mark.parametrize("token", [None, "", " \t\r\n ", 0, 42, True, [], {}])
def test_invalid_candidate_never_queries_identity(login, token):
    login.client.candidate_token = token
    login.run(login.client)
    assert_account_a(login)
    assert login.client.user_calls == 0
    assert login.messages


@pytest.mark.parametrize("cancel_at", ["before-poll", "exchange", "initialize", "identity"])
def test_cancel_before_commit_keeps_a(login, cancel_at):
    login.client.cancel_at = cancel_at
    login.state.canceled = cancel_at == "before-poll"
    login.run(login.client)
    assert_account_a(login)
    assert login.client.authorize_calls == (0 if cancel_at == "before-poll" else 1)
    assert login.client.user_calls == (1 if cancel_at == "identity" else 0)
    assert login.messages == []


@pytest.mark.parametrize("failure", ["user_error", "header_error"])
def test_canceled_verification_error_is_silent(login, failure):
    login.client.cancel_at = "identity" if failure == "user_error" else "initialize"
    setattr(login.client, failure, RuntimeError("synthetic-key-b private diagnostic"))
    login.run(login.client)
    assert_account_a(login)
    assert login.messages == []


def test_cancel_during_poll_error_is_silent(login):
    def cancel_and_fail(*args):
        login.state.canceled = True
        raise RuntimeError("synthetic-key-b private diagnostic")

    if login.provider == "alldebrid":
        login.client.poll_auth = cancel_and_fail
    else:
        login.client.authorize = cancel_and_fail
    login.run(login.client)
    assert_account_a(login)
    assert login.messages == []


def test_verified_b_is_saved_once_without_reinitializing_a_or_b(login):
    login.run(login.client)
    token_key, user_key, enabled_key = login.keys
    assert login.settings == {token_key: "synthetic-key-b", user_key: "account-b", enabled_key: "true"}
    assert len(login.writes) == 3
    assert login.events.index("verify") < login.events.index("save")
    assert login.client.token == "synthetic-key-b"
    assert login.client.headers == {"Authorization": "Bearer synthetic-key-b"}
    assert login.client.initialized.count("synthetic-key-b") == 1
    assert "synthetic-key-a" not in login.client.initialized
    assert login.client.user_calls == 1
    assert "completed" in login.events
    assert login.state.closed


def test_alldebrid_pending_poll_keeps_the_original_account_between_requests(login):
    if login.provider != "alldebrid":
        pytest.skip("AllDebrid PIN polling contract")
    login.client.pending = 1
    original_sleep = auth.ksleep

    def between_requests(*args):
        assert login.client.token == "synthetic-key-a"
        assert login.client.headers is login.client.original_headers
        original_sleep(*args)

    # Preserve the test fixture's empty delay while observing caller state.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(auth, "ksleep", between_requests)
        login.run(login.client)
    assert login.client.authorize_calls == 2
    assert login.client.user_calls == 1


def test_alldebrid_pin_start_exception_restores_a(login):
    if login.provider != "alldebrid":
        pytest.skip("AllDebrid PIN startup contract")

    def fail():
        assert login.client.token == ""
        raise RuntimeError("synthetic startup failure")

    login.client.get_ping = fail
    with pytest.raises(RuntimeError, match="synthetic startup failure"):
        login.run(login.client)
    assert login.client.token == "synthetic-key-a"
    assert login.client.headers is login.client.original_headers
    assert login.settings == login.account_a
    assert login.writes == []


@pytest.mark.parametrize("outcome", ["rejected", "http-error", "cancel", "empty-identity", "success"])
def test_actual_client_a_candidate_b_with_local_provider(login, monkeypatch, outcome):
    from lib.api.debrid.alldebrid import AllDebrid
    from lib.api.debrid.premiumize import Premiumize
    from lib.api.debrid.realdebrid import RealDebrid

    classes = {"realdebrid": RealDebrid, "alldebrid": AllDebrid, "premiumize": Premiumize}
    client_type = classes[login.provider]
    token_key, user_key, enabled_key = login.keys
    candidate = "synthetic-key-b"
    if login.provider == "realdebrid":
        login.account_a[token_key] = RealDebrid.encode_token_data("synthetic-a-id", "synthetic-a-secret", "synthetic-a-refresh")
        candidate = RealDebrid.encode_token_data("synthetic-b-id", "synthetic-b-secret", "synthetic-b-refresh")
        login.settings.update(login.account_a)

    checks, exchanges, pin_headers, mutations = [], [], [], []
    phase = SimpleNamespace(in_auth=False)

    def identity(account):
        label = "account-" + account.lower()
        return {
            "realdebrid": {"id": 1 if account == "A" else 2, "username": label},
            "alldebrid": {"status": "success", "data": {"user": {"username": label}}},
            "premiumize": {"status": "success", "customer_id": label},
        }[login.provider]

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
            path = urlsplit(self.path).path
            if path == "/oauth/device/code":
                self.send_json(200, login.client.get_device_code())
                return
            if path == "/oauth/device/credentials":
                self.send_json(200, {"client_id": "synthetic-b-id", "client_secret": "synthetic-b-secret"})
                return
            if path == "/v4.1/pin/get":
                pin_headers.append(self.headers.get("Authorization"))
                self.send_json(200, {"status": "success", "data": {"expires_in": 600, "pin": "fixture",
                    "check": "synthetic-check", "user_url": "https://example.invalid/qr"}})
                return
            if path not in ("/rest/user", "/v4.1/user", "/api/account/info"):
                self.send_json(404, {})
                return
            bearer = self.headers.get("Authorization")
            account = "A" if bearer in ("Bearer synthetic-key-a", "Bearer synthetic-access-a") else "B"
            checks.append(account)
            if account == "B" and phase.in_auth:
                mutations.append(dict(login.settings) != login.account_a)
                if outcome == "http-error":
                    self.send_json(503, {"error": "synthetic-key-b private diagnostic"})
                    return
                if outcome == "rejected":
                    rejected = {"realdebrid": {"error_code": 8},
                        "alldebrid": {"status": "error", "error": {"code": "AUTH_BAD_APIKEY"}},
                        "premiumize": {"status": "error", "customer_id": "synthetic-key-b"}}[login.provider]
                    self.send_json(401 if login.provider == "realdebrid" else 200, rejected)
                    return
                if outcome == "empty-identity":
                    self.send_json(200, {"status": "success", "data": {}})
                    return
                if outcome == "cancel":
                    login.state.canceled = True
            self.send_json(200, identity(account))

        def do_POST(self):
            path = urlsplit(self.path).path
            body = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
            if path == "/oauth/token":
                code = body.get("code", [""])[0]
                if code == "synthetic-a-refresh":
                    exchanges.append("A-refresh")
                    # Reusing old refresh credentials is deliberately rejected.
                    self.send_json(200 if exchanges.count("A-refresh") == 1 else 401,
                        {"access_token": "synthetic-access-a", "refresh_token": "synthetic-a-rotated"})
                elif code == "synthetic-device":
                    exchanges.append("B-device")
                    self.send_json(200, {"access_token": "synthetic-access-b-initial", "refresh_token": "synthetic-b-refresh"})
                elif code == "synthetic-b-refresh":
                    exchanges.append("B-refresh")
                    self.send_json(200 if exchanges.count("B-refresh") == 1 else 401,
                        {"access_token": "synthetic-access-b", "refresh_token": "synthetic-b-rotated"})
                else:
                    self.send_json(400, {"error_code": 8})
                return
            if path == "/v4.1/pin/check":
                pin_headers.append(self.headers.get("Authorization"))
                self.send_json(200, {"status": "success", "data": {"activated": True, "apikey": candidate}})
                return
            if path == "/token":
                self.send_json(200, login.client.get_device_code() if "response_type" in body else {"access_token": candidate})
                return
            self.send_json(404, {})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = "http://127.0.0.1:%s" % server.server_port
    monkeypatch.setattr(client_type, "BASE_URL", origin + {"realdebrid": "/rest", "alldebrid": "/v4.1", "premiumize": "/api"}[login.provider])
    if login.provider == "realdebrid":
        monkeypatch.setattr(client_type, "OAUTH_URL", origin + "/oauth")
    if login.provider == "premiumize":
        monkeypatch.setattr(client_type, "OAUTH_TOKEN_URL", origin + "/token")
    client = client_type(login.account_a[token_key])
    client.session.trust_env = False
    original_headers = client.headers
    get_user = {"realdebrid": client.get_user if login.provider == "realdebrid" else None,
        "alldebrid": client.get_user_info if login.provider == "alldebrid" else None,
        "premiumize": client.get_account_info if login.provider == "premiumize" else None}[login.provider]
    try:
        assert "account-a" in repr(get_user())
        phase.in_auth = True
        login.run(client)
        phase.in_auth = False
        if outcome == "success":
            assert login.settings == {token_key: candidate, user_key: "account-b", enabled_key: "true"}
            assert client.token == candidate
            assert "account-b" in repr(get_user())
            assert checks == ["A", "B", "B"]
            assert "completed" in login.events
            assert len(login.writes) == 3
        else:
            assert login.settings == login.account_a
            assert login.writes == []
            assert client.token == login.account_a[token_key]
            assert client.headers is original_headers
            assert "account-a" in repr(get_user())
            assert checks == ["A", "B", "A"]
            assert "completed" not in login.events
            assert "synthetic-key-b" not in repr(login.messages)
            assert "private diagnostic" not in repr(login.messages)
        assert mutations == [False]
        if login.provider == "realdebrid":
            assert exchanges == ["A-refresh", "B-device", "B-refresh"]
        if login.provider == "alldebrid":
            assert pin_headers == ["Bearer ", "Bearer "]
        print(json.dumps(dict(provider=login.provider, outcome=outcome, account_checks=checks,
            exchanges=exchanges, writes=len(login.writes), saved_before_verification=any(mutations),
            remote_requests=0)))
    finally:
        client.session.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
