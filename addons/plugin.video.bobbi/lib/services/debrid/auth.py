import contextlib
from time import time

from lib.gui.qr_progress_dialog import QRProgressDialog
from lib.jacktook.utils import ADDON_PATH
from lib.utils.debrid.qrcode_utils import make_qrcode
from lib.utils.general.utils import DebridType
from lib.utils.kodi.utils import (
    copy2clip,
    dialog_ok,
    progressDialog,
    set_setting,
    translation,
)
from lib.utils.kodi.utils import (
    sleep as ksleep,
)


@contextlib.contextmanager
def _temporary_client_auth(client, token):
    previous_token, previous_headers = client.token, client.headers
    try:
        client.token = token
        client.initialize_headers()
        yield
    finally:
        # RealDebrid initialization exchanges tokens; restore the exact working state.
        client.token, client.headers = previous_token, previous_headers


def _verify_auth_candidate(client, token, get_identity, is_canceled):
    if is_canceled():
        return
    try:
        if not isinstance(token, str) or not token.strip():
            raise ValueError("Invalid candidate token")
        with _temporary_client_auth(client, token):
            if is_canceled():
                return
            username = get_identity()
            if (not isinstance(username, str) or not username.strip()
                    or not username.strip().isprintable()):
                raise ValueError("Invalid account identity")
            verified_headers = client.headers
    except Exception:
        if is_canceled():
            return
        # Provider diagnostics can include credentials. Never display them here.
        raise ValueError("Account verification failed.") from None
    if not is_canceled():
        return token, verified_headers, username.strip()


def run_realdebrid_auth(client):
    response = client.get_device_code()
    if not response:
        return

    sleep_interval = int(response["interval"])
    expires_in = int(response["expires_in"])
    device_code = response["device_code"]
    user_code = response["user_code"]
    auth_url = response["direct_verification_url"]

    qr_code = make_qrcode(auth_url)
    copy2clip(auth_url)

    progress_dialog = QRProgressDialog("qr_dialog.xml", ADDON_PATH)
    progress_dialog.setup(
        translation(90594),
        qr_code,
        auth_url,
        user_code,
        DebridType.RD,
    )
    progress_dialog.show_dialog()

    start_time = time()
    while time() - start_time < expires_in:
        ksleep(1000 * sleep_interval)
        if progress_dialog.iscanceled:
            progress_dialog.close_dialog()
            return
        try:
            auth_response = client.authorize(device_code)
        except Exception:
            continue
        try:
            if "token" in auth_response:
                verified = _verify_auth_candidate(
                    client, auth_response["token"],
                    lambda: client.get_user()["username"],
                    lambda: progress_dialog.iscanceled,
                )
                if verified is None:
                    progress_dialog.close_dialog()
                    return
                client.token, client.headers, username = verified
                set_setting("real_debrid_token", client.token)
                set_setting("real_debid_authorized", "true")
                set_setting("real_debrid_user", username)
                progress_dialog.update_progress(100, translation(90545))
                progress_dialog.close_dialog()
                return

            elapsed = time() - start_time
            percent = int((elapsed / expires_in) * 100)
            progress_dialog.update_progress(percent)
        except Exception:
            progress_dialog.close_dialog()
            if not progress_dialog.iscanceled:
                dialog_ok(translation(90548), translation(90547) % "Account verification failed.")
            return
    progress_dialog.close_dialog()  # Device code expired.


def run_alldebrid_auth(client):
    with _temporary_client_auth(client, ""):
        response = client.get_ping()
    result = response["data"]

    expires_in = int(result["expires_in"])
    sleep_interval = 5
    user_code = result["pin"]
    check_id = result["check"]
    user_url = result["user_url"]

    qr_code = make_qrcode(user_url)
    copy2clip(user_url)

    progress_dialog = QRProgressDialog("qr_dialog.xml", ADDON_PATH)
    progress_dialog.setup(
        translation(90604) % DebridType.AD,
        qr_code,
        user_url,
        user_code,
        DebridType.AD,
    )
    progress_dialog.show_dialog()

    start_time = time()
    while time() - start_time < expires_in:
        ksleep(1000 * sleep_interval)
        if progress_dialog.iscanceled:
            progress_dialog.close_dialog()
            return
        try:
            with _temporary_client_auth(client, ""):
                response = client.poll_auth(check_id, user_code)
            if not response["activated"]:
                elapsed = time() - start_time
                percent = int((elapsed / expires_in) * 100)
                progress_dialog.update_progress(percent)
                continue
            if "apikey" in response:
                verified = _verify_auth_candidate(
                    client, response["apikey"],
                    lambda: client.get_user_info()["user"]["username"],
                    lambda: progress_dialog.iscanceled,
                )
                if verified is None:
                    progress_dialog.close_dialog()
                    return
                client.token, client.headers, username = verified
                set_setting("alldebrid_token", client.token)
                set_setting("alldebrid_authorized", "true")
                set_setting("alldebrid_user", username)

                progress_dialog.update_progress(100, translation(90545))
                progress_dialog.close_dialog()
                return

            elapsed = time() - start_time
            percent = int((elapsed / expires_in) * 100)
            progress_dialog.update_progress(percent)
        except Exception:
            progress_dialog.close_dialog()
            if not progress_dialog.iscanceled:
                dialog_ok(translation(90548), translation(90547) % "Account verification failed.")
            return
    progress_dialog.close_dialog()  # Device code expired.


def run_premiumize_auth(client):
    response = client.get_device_code()
    user_code = response["user_code"]
    copy2clip(user_code)
    content = "{}[CR]{}[CR]{}".format(
        translation(90540),
        translation(90541) % response.get("verification_uri"),
        translation(90542) % user_code,
    )
    progressDialog.create(translation(90543))
    progressDialog.update(-1, content)

    device_code = response["device_code"]
    expires_in = int(response["expires_in"])
    sleep_interval = int(response["interval"])
    start_time = time()
    time_passed = 0

    while not progressDialog.iscanceled() and time_passed < expires_in:
        ksleep(1000 * sleep_interval)
        if progressDialog.iscanceled():
            break
        try:
            auth_response = client.authorize(device_code)
            if "error" in auth_response:
                time_passed = time() - start_time
                progress = int(100 * time_passed / float(expires_in))
                progressDialog.update(progress, content)
                continue

            def get_identity():
                account_info = client.get_account_info()
                if account_info.get("status") == "success":
                    return account_info["customer_id"]

            verified = _verify_auth_candidate(
                client, auth_response["access_token"], get_identity, progressDialog.iscanceled,
            )
            if verified is None:
                break
            client.token, client.headers, username = verified
            set_setting("premiumize_token", client.token)
            set_setting("premiumize_authorized", "true")
            set_setting("premiumize_user", username)
            progressDialog.close()
            dialog_ok(translation(90544), translation(90545))
            return
        except Exception:
            if not progressDialog.iscanceled():
                dialog_ok(translation(90546), translation(90547) % "Account verification failed.")
            break

    with contextlib.suppress(Exception):
        progressDialog.close()


def run_torbox_auth(client):
    response = client.get_device_code()
    if not response or not response.get("success"):
        return

    data = response.get("data", {})
    sleep_interval = int(data.get("interval", 5))
    expires_in = int(data.get("expires_in", 600))
    device_code = data.get("device_code")
    user_code = data.get("code")
    auth_url = data.get("verification_url")
    friendly_url = data.get("friendly_verification_url") or auth_url

    qr_code = make_qrcode(auth_url)
    copy2clip(auth_url)

    progress_dialog = QRProgressDialog("qr_dialog.xml", ADDON_PATH)
    progress_dialog.setup(
        translation(90595),
        qr_code,
        friendly_url,
        user_code,
        DebridType.TB,
    )
    progress_dialog.show_dialog()

    start_time = time()
    while time() - start_time < expires_in:
        ksleep(1000 * sleep_interval)
        if progress_dialog.iscanceled:
            progress_dialog.close_dialog()
            return
        try:
            auth_response = client.authorize(device_code)
        except Exception:
            continue
        try:
            if "token" in auth_response:
                if progress_dialog.iscanceled:
                    progress_dialog.close_dialog()
                    return
                candidate_token = auth_response["token"]
                if not isinstance(candidate_token, str) or not candidate_token.strip():
                    raise ValueError("TorBox account verification failed.")
                previous_token = client.token
                try:
                    # A failed replacement must not overwrite the working account.
                    client.token = candidate_token
                    client.initialize_headers()
                    user_data = client.get_user()
                    if (not isinstance(user_data, dict)
                            or user_data.get("success") is not True
                            or not isinstance(user_data.get("data"), dict)):
                        raise ValueError("Invalid account response")
                    username = user_data["data"].get("email")
                    username = username.strip() if isinstance(username, str) else ""
                    if not username or not username.isprintable():
                        # The official user response also identifies accounts by integer id.
                        user_id = user_data["data"].get("id")
                        if not isinstance(user_id, int) or isinstance(user_id, bool):
                            raise ValueError("Invalid account response")
                        username = f"TorBox #{user_id}"
                except Exception:
                    # Provider diagnostics can contain credentials; show a fixed error.
                    if progress_dialog.iscanceled:
                        progress_dialog.close_dialog()
                        return
                    raise ValueError("TorBox account verification failed.") from None
                finally:
                    client.token = previous_token
                    client.initialize_headers()

                if progress_dialog.iscanceled:
                    progress_dialog.close_dialog()
                    return
                client.token = candidate_token
                client.initialize_headers()
                set_setting("torbox_token", candidate_token)
                set_setting("torbox_user", username)
                set_setting("torbox_enabled", "true")

                progress_dialog.update_progress(100, translation(90545))
                progress_dialog.close_dialog()
                dialog_ok(translation(90544), translation(90549))
                return

            elapsed = time() - start_time
            percent = int((elapsed / expires_in) * 100)
            progress_dialog.update_progress(percent)
        except Exception as error:
            progress_dialog.close_dialog()
            dialog_ok(translation(90548), translation(90547) % error)
            return
    progress_dialog.close_dialog()  # Device code expired.


def run_offcloud_auth(client):
    response = client.get_device_code()
    if not response:
        return

    sleep_interval = int(response.get("interval", 5))
    expires_in = int(response.get("expires_in", 600))
    device_code = response.get("device_code")
    user_code = response.get("user_code")
    auth_url = response.get("verification_uri")
    qr_url = response.get("verification_uri_complete") or auth_url
    if not device_code or not user_code or not auth_url:
        return

    qr_code = make_qrcode(qr_url)
    copy2clip(qr_url)

    progress_dialog = QRProgressDialog("qr_dialog.xml", ADDON_PATH)
    progress_dialog.setup(
        translation(90604) % DebridType.OC,
        qr_code,
        auth_url,
        user_code,
        DebridType.OC,
    )
    progress_dialog.show_dialog()

    start_time = time()
    while time() - start_time < expires_in:
        ksleep(1000 * sleep_interval)
        if progress_dialog.iscanceled:
            progress_dialog.close_dialog()
            return

        auth_response = client.authorize(device_code)
        error_code = auth_response.get("error") if isinstance(auth_response, dict) else None
        if error_code == "authorization_pending":
            elapsed = time() - start_time
            progress_dialog.update_progress(int((elapsed / expires_in) * 100))
            continue
        if error_code == "slow_down":
            sleep_interval += 5
            elapsed = time() - start_time
            progress_dialog.update_progress(int((elapsed / expires_in) * 100))
            continue
        if error_code in ("expired_token", "access_denied"):
            progress_dialog.close_dialog()
            dialog_ok(translation(90548), auth_response.get("error_description", error_code))
            return

        try:
            access_token = auth_response.get("access_token")
            if access_token:
                client.token = str(access_token)
                set_setting("offcloud_token", client.token)
                set_setting("offcloud_authorized", "true")
                client.initialize_headers()

                with contextlib.suppress(Exception):
                    account_info = client.get_account_info()
                    user = account_info.get("email") or account_info.get("user_id")
                    if user:
                        set_setting("offcloud_user", str(user))

                progress_dialog.update_progress(100, translation(90545))
                progress_dialog.close_dialog()
                dialog_ok(translation(90544), translation(90545))
                return

            elapsed = time() - start_time
            progress_dialog.update_progress(int((elapsed / expires_in) * 100))
        except Exception as error:
            progress_dialog.close_dialog()
            dialog_ok(translation(90548), translation(90547) % error)
            return

    with contextlib.suppress(Exception):
        progress_dialog.close_dialog()


def run_debrider_auth(client):
    response = client.get_device_code()
    if not response:
        return

    interval = int(response["interval"])
    expires_in = int(response["expires_in"])
    device_code = response["device_code"]
    user_code = response["user_code"]
    auth_url = response["verification_url"]
    qr_code = make_qrcode(auth_url)
    copy2clip(auth_url)

    progress_dialog = QRProgressDialog("qr_dialog.xml", ADDON_PATH)
    progress_dialog.setup(translation(90596), qr_code, auth_url, user_code, DebridType.DB)
    progress_dialog.show_dialog()

    start_time = time()
    while time() - start_time < expires_in:
        if progress_dialog.iscanceled:
            progress_dialog.close_dialog()
            return
        elapsed = time() - start_time
        percent = int((elapsed / expires_in) * 100)
        progress_dialog.update_progress(percent)
        try:
            auth_response = client.get_device_auth_status(device_code)
            if "apikey" in auth_response:
                client.token = auth_response["apikey"]
                progress_dialog.close_dialog()
                set_setting("debrider_token", client.token)
                set_setting("debrider_authorized", "true")
                client.initialize_headers()
                dialog_ok(translation(90544), translation(90545))
                return
            ksleep(1000 * interval)
        except Exception as error:
            progress_dialog.close_dialog()
            dialog_ok(translation(90546), translation(90547) % error)
            return
    progress_dialog.close_dialog()  # Device code expired.
