import contextlib
import datetime
import importlib
import json
import math
import random
import sys
import time
from typing import Any, Dict

import requests
import xbmc

from lib.api.trakt.base_cache import BASE_DELETE, connect_database
from lib.api.trakt.lists_cache import lists_cache, lists_cache_object
from lib.api.trakt.main_cache import cache_object
from lib.api.trakt.trakt_cache import (
    cache_trakt_object,
    clear_trakt_collection_watchlist_data,
    clear_trakt_favorites,
    clear_trakt_list_contents_data,
    clear_trakt_list_data,
    trakt_watched_cache,
)
from lib.api.trakt.trakt_utils import clean_ids, is_trakt_auth, sort_for_article, sort_list
from lib.gui.qr_progress_dialog import QRProgressDialog
from lib.jacktook.utils import ADDON_NAME, ADDON_PATH, ADDON_VERSION
from lib.utils.debrid.qrcode_utils import make_qrcode
from lib.utils.general.utils import set_pluging_category
from lib.utils.kodi.settings import (
    EMPTY_USER,
    trakt_client,
    trakt_lists_sort_order,
    trakt_secret,
)
from lib.utils.kodi.utils import (
    copy2clip,
    get_datetime,
    get_property,
    kodilog,
    notification,
    set_property,
    set_setting,
    sleep,
    translation,
)


class TraktBase:
    OAUTH_EXPIRY_FALLBACK_SECONDS = 82800  # Preserve the existing 23-hour compatibility window.
    OAUTH_CREATED_AT_FUTURE_TOLERANCE_SECONDS = 300  # Allow five minutes of server clock skew.
    USER_AGENT_FALLBACK_NAME = "Jacktook"
    USER_AGENT_FALLBACK_VERSION = "0.0.0"
    OVERLOAD_RETRY_STATUS_CODES = (502, 503, 504)
    OVERLOAD_RETRY_DELAY_SECONDS = 30
    OVERLOAD_RETRY_MAX_DELAY_SECONDS = 60
    RATE_LIMIT_RETRY_FALLBACK_SECONDS = 1

    def __init__(self):
        self.api_endpoint = "https://api.trakt.tv/%s"
        self.timeout = 20
        self.empty_setting_check = (None, "empty_setting", "")
        self.standby_date = "2050-01-01T01:00:00.000Z"
        self.trakt_user = EMPTY_USER

    def ensure_token_valid(self):
        expires = get_property("trakt_expires")
        refresh_token = get_property("trakt_refresh")
        if expires and refresh_token:
            try:
                expires = float(expires)
            except Exception as e:
                kodilog(f"Error checking token expiry: {e}")
                return None

            # Refresh if less than 1 hour left
            if expires - time.time() < 3600:
                self.trakt_refresh = refresh_token
                try:
                    return self.trakt_refresh_token()
                except Exception as e:
                    kodilog(f"Error refreshing Trakt token: {e}")
                    return False
        return None

    @staticmethod
    def _finite_positive_number(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            if not math.isfinite(value) or value <= 0:
                return None
            return float(value)
        except (OverflowError, ValueError):
            return None

    def _oauth_token_expiration(self, response, receipt_time=None):
        receipt_time = time.time() if receipt_time is None else receipt_time
        expires_in = self._finite_positive_number(response.get("expires_in"))
        if expires_in is None:
            kodilog("Invalid Trakt OAuth expires_in; using the 23-hour compatibility fallback")
            return receipt_time + self.OAUTH_EXPIRY_FALLBACK_SECONDS

        created_at = self._finite_positive_number(response.get("created_at"))
        if created_at is not None and not math.isfinite(created_at + expires_in):
            kodilog("Invalid Trakt OAuth expiration; using the 23-hour compatibility fallback")
            return receipt_time + self.OAUTH_EXPIRY_FALLBACK_SECONDS
        if (
            created_at is None
            or created_at > receipt_time + self.OAUTH_CREATED_AT_FUTURE_TOLERANCE_SECONDS
        ):
            if created_at is not None:
                kodilog("Trakt OAuth created_at is too far in the future; using local receipt time")
            created_at = receipt_time

        expiration = created_at + expires_in
        if not math.isfinite(expiration):
            kodilog("Invalid Trakt OAuth expiration; using the 23-hour compatibility fallback")
            return receipt_time + self.OAUTH_EXPIRY_FALLBACK_SECONDS
        return expiration

    def no_client_key(self):
        notification(translation(90382))
        return None

    def no_secret_key(self):
        notification(translation(90383))
        return None

    @staticmethod
    def _auth_state():
        return get_property("trakt_token"), get_property("trakt_refresh")

    def _auth_current(self, expected):
        return expected is None or self._auth_state() == expected

    def _handle_unauthorized(self, expected_state=None):
        if not self._auth_current(expected_state):
            return False
        kodilog("Trakt unauthorized - Revoking authentication without wiping local snapshot")
        set_property("trakt_token", "")
        set_property("trakt_refresh", "")
        set_property("trakt_expires", "")
        set_setting("trakt_user", EMPTY_USER)
        set_setting("is_trakt_auth", "false")
        notification(translation(90408), time=5000)

    @classmethod
    def _trakt_user_agent(cls):
        def metadata_value(value, fallback):
            if not isinstance(value, str):
                return fallback
            value = value.strip()
            if not value or "\r" in value or "\n" in value:
                return fallback
            return value

        name = metadata_value(ADDON_NAME, cls.USER_AGENT_FALLBACK_NAME)
        version = metadata_value(ADDON_VERSION, cls.USER_AGENT_FALLBACK_VERSION)
        return f"{name}/{version}"

    def _trakt_headers(self, client_id=None):
        return {
            "Content-Type": "application/json",
            "trakt-api-version": "2",
            "trakt-api-key": trakt_client() if client_id is None else client_id,
            "User-Agent": self._trakt_user_agent(),
        }

    @staticmethod
    def _is_safe_retry_request(method, data, is_delete):
        return method not in ("post", "delete") and data is None and not is_delete

    @classmethod
    def _retry_delay(cls, response):
        if response.status_code == 429:
            fallback_delay = cls.RATE_LIMIT_RETRY_FALLBACK_SECONDS
        elif response.status_code in cls.OVERLOAD_RETRY_STATUS_CODES:
            fallback_delay = cls.OVERLOAD_RETRY_DELAY_SECONDS
        else:
            return None
        try:
            retry_after = float(response.headers.get("Retry-After"))
        except (AttributeError, TypeError, ValueError):
            return fallback_delay
        if not math.isfinite(retry_after) or retry_after < 0:
            return fallback_delay
        return min(retry_after, cls.OVERLOAD_RETRY_MAX_DELAY_SECONDS)

    @staticmethod
    def _wait_for_retry(delay):
        monitor = xbmc.Monitor()
        deadline = time.monotonic() + delay
        while True:
            if monitor.abortRequested():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            sleep(max(1, int(min(remaining, 0.25) * 1000)))

    @staticmethod
    def _safe_route_label(path):
        if not isinstance(path, str):
            return "other"

        route = path.split("?", 1)[0].strip("/")
        if route == "lists/trending":
            return "lists_trending"
        if route == "lists/popular":
            return "lists_popular"

        segments = route.split("/")
        if (
            len(segments) == 3
            and segments[0] == "lists"
            and segments[1]
            and segments[2] == "items"
        ):
            return "list_items_by_id"
        if (
            len(segments) == 5
            and segments[0] == "users"
            and segments[1]
            and segments[2] == "lists"
            and segments[3]
            and segments[4] == "items"
        ):
            return "list_items_by_user"
        return "other"

    def call_trakt(
        self,
        path,
        params=None,
        data=None,
        is_delete=False,
        with_auth=True,
        method=None,
        pagination=False,
        page_no=1,
        _auth_token=None,
    ):
        params = params or {}
        headers = self._trakt_headers()

        if headers["trakt-api-key"] in self.empty_setting_check:
            return self.no_client_key()

        request_auth_state = None
        if with_auth:
            if _auth_token is None and self.ensure_token_valid() is False:
                return None
            request_auth_state = self._auth_state()
            token = request_auth_state[0] if _auth_token is None else _auth_token

            if token:
                headers["Authorization"] = f"Bearer {token}"

        if pagination:
            params["page"] = page_no

        try:
            response = self._send_request(path, params, data, headers, is_delete, method)
            if not self._auth_current(request_auth_state):
                response.close()
                return None

            if self._is_safe_retry_request(method, data, is_delete):
                retry_delay = self._retry_delay(response)
                if retry_delay is not None:
                    if response.status_code == 429:
                        kodilog(f"Trakt Rate Limit Exceeded. Retrying in {retry_delay:g} seconds.")
                    else:
                        kodilog(
                            f"Trakt service overloaded ({response.status_code}). "
                            f"Retrying in {retry_delay:g} seconds."
                        )
                    if self._wait_for_retry(retry_delay):
                        if not self._auth_current(request_auth_state):
                            response.close()
                            return None
                        response = self._send_request(
                            path, params, data, headers, is_delete, method
                        )

            if not self._auth_current(request_auth_state):
                response.close()
                return None
            kodilog(f"Trakt response status code: {response.status_code}")
            response.raise_for_status()
        except requests.HTTPError as error:
            status_code = response.status_code
            if (
                status_code == 409
                and path == "scrobble/stop"
                and self._is_post_request(method, data)
            ):
                kodilog(
                    "Trakt duplicate scrobble/stop conflict ignored (HTTP 409)",
                    level=xbmc.LOGDEBUG,
                )
                return None
            if status_code == 401:
                if "Authorization" in headers and _auth_token is None:
                    self._handle_unauthorized(request_auth_state)
                return None

            status_code = response.status_code
            error_messages = {
                400: "Bad Request",
                401: "Unauthorized",
                403: "Forbidden",
                404: "Not Found",
                422: "Unprocessable Entity",
                429: "Rate Limit Exceeded",
                500: "Internal Server Error",
                502: "Bad Gateway",
                503: "Service Unavailable",
                504: "Gateway Timeout",
            }
            error_message = error_messages.get(status_code, f"HTTP Error: {status_code}")
            route = self._safe_route_label(path)
            kodilog(
                f"Trakt API error [route={route}] (HTTP {status_code}): {response.text}",
                level=xbmc.LOGERROR,
            )
            raise ProviderException(
                f"Trakt API error: {error_message}",
                status_code=status_code,
                operation=self._request_operation(method, data, is_delete),
            ) from error
        except requests.RequestException as error:
            route = self._safe_route_label(path)
            kodilog(f"Trakt API transport error [route={route}]", level=xbmc.LOGERROR)
            raise ProviderException(
                "Trakt API request failed",
                operation=self._request_operation(method, data, is_delete),
            ) from error

        return self._process_response(response, method, pagination)

    @staticmethod
    def _is_post_request(method, data):
        return method == "post" or (
            method not in ("delete", "sort_by_headers") and data is not None
        )

    @classmethod
    def _request_operation(cls, method, data, is_delete):
        if method == "delete" or is_delete:
            return "delete"
        if cls._is_post_request(method, data):
            return "write"
        return "read"

    def _send_request(self, path, params, data, headers, is_delete, method):
        url = self.api_endpoint % path
        kodilog(f"Trakt URL: {url}")
        if method == "post":
            return requests.post(url, json=data, headers=headers, timeout=self.timeout)
        elif method == "delete":
            return requests.delete(url, json=data, headers=headers, timeout=self.timeout)
        elif method == "sort_by_headers":
            return requests.get(url, params=params, headers=headers, timeout=self.timeout)
        elif data is not None:
            return requests.post(url, json=data, headers=headers, timeout=self.timeout)
        elif is_delete:
            return requests.delete(url, headers=headers, timeout=self.timeout)
        else:
            return requests.get(url, params=params, headers=headers, timeout=self.timeout)

    def _process_response(self, response, method, pagination):
        response.encoding = "utf-8"
        try:
            result = response.json()
        except ValueError:
            return None

        if method == "sort_by_headers":
            headers = response.headers
            if "X-Sort-By" in headers and "X-Sort-How" in headers:
                with contextlib.suppress(Exception):
                    result = sort_list(headers["X-Sort-By"], headers["X-Sort-How"], result)

        if pagination:
            pagination_headers = (
                "X-Pagination-Page",
                "X-Pagination-Limit",
                "X-Pagination-Page-Count",
                "X-Pagination-Item-Count",
            )
            pagination_data = {}
            for header in pagination_headers:
                value = response.headers.get(header)
                try:
                    pagination_data[header] = int(value) if value is not None else None
                except (TypeError, ValueError):
                    pagination_data[header] = None
            return result, pagination_data
        return result

    def get_trakt(self, params):
        try:
            path_insert = params.get("path_insert")
            if path_insert is not None:
                if not isinstance(path_insert, (tuple)):
                    path_insert = (path_insert,)
                formatted_path = params["path"] % path_insert
            else:
                formatted_path = params["path"]

            result = self.call_trakt(
                formatted_path,
                params=params.get("params", {}),
                data=params.get("data"),
                is_delete=params.get("is_delete", False),
                with_auth=params.get("with_auth", False),
                method=params.get("method"),
                pagination=params.get("pagination", True),
                page_no=params.get("page_no"),
            )
            if result is not None:
                if params.get("pagination", True):
                    if params.get("return_pagination"):
                        return result
                    if isinstance(result, (list, tuple)) and len(result) > 0:
                        return result[0]
                    return []
                return result
        except KeyError as e:
            kodilog(f"KeyError in get_trakt: {e}")
            raise
        except TypeError as e:
            kodilog(f"TypeError in get_trakt: {e}")
            raise

    def trakt_refresh_token(self):
        auth_state = self._auth_state()
        if self.trakt_refresh != auth_state[1]:
            return False
        CLIENT_ID = trakt_client()
        if CLIENT_ID in self.empty_setting_check:
            self.no_client_key()
            return False
        CLIENT_SECRET = trakt_secret()
        if CLIENT_SECRET in self.empty_setting_check:
            self.no_secret_key()
            return False
        data = {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
            "grant_type": "refresh_token",
            "refresh_token": auth_state[1],
        }
        response = self.call_trakt("oauth/token", data=data, with_auth=False)
        if not self._auth_current(auth_state):
            return False
        if response and isinstance(response, dict):
            set_property("trakt_token", response["access_token"])
            set_property("trakt_refresh", response["refresh_token"])
            set_property("trakt_expires", str(self._oauth_token_expiration(response)))
            return True
        self._handle_unauthorized(auth_state)
        return False

    def get_trakt_id_by_tmdb(self, tmdb_id, media_type="movie"):
        trakt_object = self.get_trakt_object_by_tmdb(tmdb_id, media_type)
        if trakt_object:
            try:
                return trakt_object["ids"]["trakt"]
            except (KeyError, TypeError):
                return None
        return None

    def get_trakt_object_by_tmdb(self, tmdb_id, media_type="movie"):
        params = {
            "path": "search/tmdb/%s",
            "path_insert": tmdb_id,
            "params": {"type": media_type},
            "with_auth": False,
            "pagination": False,
        }
        results = self.get_trakt(params)
        if results and isinstance(results, list) and len(results) > 0:
            try:
                return results[0][media_type]
            except (KeyError, IndexError, TypeError):
                return None
        return None


class TraktAuthentication(TraktBase):
    def __init__(self):
        super().__init__()

    def get_user_settings(self):
        params = {
            "path": "users/settings",
            "path_insert": (),
            "with_auth": True,
            "pagination": False,
        }
        return self.get_trakt(params)

    def get_account_stats(self):
        params = {
            "path": "users/me/stats",
            "with_auth": True,
            "pagination": False,
        }
        return self.get_trakt(params)

    def trakt_get_device_code(self):
        CLIENT_ID = trakt_client()
        if CLIENT_ID in self.empty_setting_check:
            return self.no_client_key()
        data = {"client_id": CLIENT_ID}
        try:
            device_codes = self.call_trakt("oauth/device/code", data=data, with_auth=False)
        except ProviderException as error:
            self._device_auth_failure(error.user_message)
            return None
        except Exception as error:
            self._device_auth_failure(f"Unable to request a device code: {error}")
            return None
        if not self._validate_device_code(device_codes):
            self._device_auth_failure(
                "Trakt returned an invalid device code response. Retry authorization."
            )
            return None
        return device_codes

    @staticmethod
    def _validate_device_code(device_codes):
        if not isinstance(device_codes, dict):
            return False
        required_strings = ("device_code", "user_code", "verification_url")
        if any(
            not isinstance(device_codes.get(key), str) or not device_codes[key]
            for key in required_strings
        ):
            return False
        for key in ("expires_in", "interval"):
            value = device_codes.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return False
            try:
                valid_timing = math.isfinite(value) and value > 0
            except OverflowError:
                valid_timing = False
            if not valid_timing:
                return False
        return True

    @staticmethod
    def _wait_for_device_poll(delay, progress_dialog, monitor):
        wait_deadline = time.monotonic() + delay
        while True:
            if progress_dialog.iscanceled or monitor.abortRequested():
                return False
            remaining = wait_deadline - time.monotonic()
            if remaining <= 0:
                return True
            sleep(max(1, int(min(remaining, 0.25) * 1000)))

    def _device_auth_failure(self, message):
        self._device_auth_failure_shown = True
        kodilog(f"Trakt device authorization failed: {message}")
        notification(f"{translation(90384)}: {message}", time=5000)

    def trakt_get_device_token(self, device_codes):
        CLIENT_ID = trakt_client()
        if CLIENT_ID in self.empty_setting_check:
            return self.no_client_key()
        CLIENT_SECRET = trakt_secret()
        if CLIENT_SECRET in self.empty_setting_check:
            return self.no_secret_key()
        if not self._validate_device_code(device_codes):
            self._device_auth_failure("Invalid device code data. Restart authorization.")
            return None
        headers = self._trakt_headers(CLIENT_ID)
        data = {
            "code": device_codes["device_code"],
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
        }
        expires_in = float(device_codes["expires_in"])
        poll_interval = float(device_codes["interval"])
        user_code = str(device_codes["user_code"])
        verification_url = str(device_codes["verification_url"])

        qr_code = make_qrcode(verification_url)
        with contextlib.suppress(BaseException):
            copy2clip(user_code)

        progressDialog = QRProgressDialog("qr_dialog.xml", ADDON_PATH)
        monitor = xbmc.Monitor()
        deadline = time.monotonic() + expires_in
        try:
            progressDialog.setup(
                translation(90563),
                qr_code,
                verification_url,
                user_code,
                "",
                is_debrid=False,
            )
            progressDialog.show_dialog()

            while True:
                if progressDialog.iscanceled or monitor.abortRequested():
                    kodilog("Trakt device authorization cancelled")
                    return None

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._device_auth_failure("Device code expired. Restart authorization.")
                    return None

                if not self._wait_for_device_poll(
                    min(poll_interval, remaining), progressDialog, monitor
                ):
                    kodilog("Trakt device authorization cancelled")
                    return None
                if time.monotonic() >= deadline:
                    self._device_auth_failure("Device code expired. Restart authorization.")
                    return None

                try:
                    response = requests.post(
                        self.api_endpoint % "oauth/device/token",
                        data=json.dumps(data),
                        headers=headers,
                        timeout=self.timeout,
                    )
                except requests.RequestException as error:
                    self._device_auth_failure(f"Token polling request failed: {error}")
                    return None

                status_code = response.status_code
                if status_code == 200:
                    try:
                        result = response.json()
                    except ValueError as error:
                        self._device_auth_failure(f"Invalid token response: {error}")
                        return None
                    if not isinstance(result, dict) or not all(
                        result.get(key) for key in ("access_token", "refresh_token")
                    ):
                        self._device_auth_failure("Trakt returned an incomplete token response.")
                        return None
                    progressDialog.update_progress(100, translation(90545))
                    return result
                if status_code == 400:
                    elapsed = expires_in - max(deadline - time.monotonic(), 0)
                    progressDialog.update_progress(min(int(100 * elapsed / expires_in), 99))
                    continue

                terminal_errors = {
                    404: "Device code is invalid. Restart authorization.",
                    409: "Device code was already used. Restart authorization.",
                    410: "Device code expired. Restart authorization.",
                    418: "Authorization was denied by the user.",
                }
                if status_code in terminal_errors:
                    self._device_auth_failure(terminal_errors[status_code])
                    return None
                if status_code == 429:
                    poll_interval = min(max(poll_interval * 2, poll_interval + 1), 60)
                    kodilog(
                        "Trakt device authorization rate limited; "
                        f"polling in {poll_interval:g} seconds"
                    )
                    continue

                self._device_auth_failure(
                    f"Unexpected token polling response ({status_code}). Retry authorization."
                )
                return None
        except Exception as error:
            self._device_auth_failure(f"Unexpected polling failure: {error}")
            return None
        finally:
            with contextlib.suppress(BaseException):
                progressDialog.close_dialog()

    def trakt_authenticate(self):
        auth_state = self._auth_state()
        self._device_auth_failure_shown = False
        code = self.trakt_get_device_code()
        if not code:
            return False
        token = self.trakt_get_device_token(code)
        if not token:
            kodilog("Trakt authentication failed, no token received")
            if not self._device_auth_failure_shown:
                notification(translation(90384), time=3000)
            return False
        if not self._auth_current(auth_state):
            return False
        try:
            if not isinstance(token, dict) or any(
                not isinstance(token.get(key), str) or not token[key].strip()
                for key in ("access_token", "refresh_token")
            ):
                return False
            expiration = str(self._oauth_token_expiration(token))
            # A pending account must not replace the active bearer while its
            # identity request is in flight: concurrent syncs still belong to A.
            user = self.call_trakt("users/me", _auth_token=token["access_token"])
            if not self._auth_current(auth_state):
                return False
            username = user.get("username") if isinstance(user, dict) else None
            if not isinstance(username, str) or not username.strip():
                return False
            username = username.strip()
            set_setting("is_trakt_auth", "false")
            set_property("trakt_token", token["access_token"])
            set_property("trakt_refresh", token["refresh_token"])
            set_property("trakt_expires", expiration)
            set_setting("trakt_user", username)
            with contextlib.suppress(Exception):
                from lib.api.trakt.trakt_cache import trakt_watched_cache
                trakt_watched_cache.bind_account(username)
            set_setting("is_trakt_auth", "true")
            notification(translation(90385), time=3000)
            return True
        except Exception:
            kodilog("Trakt candidate identity failed; preserving the existing login")
            notification(translation(90384), time=3000)
            return False

    def trakt_revoke_authentication(self):
        kodilog("Revoking Trakt authentication")
        _resolve_export("TraktCache")().clear_all_trakt_cache_data()
        CLIENT_ID = trakt_client()
        if CLIENT_ID in self.empty_setting_check:
            return self.no_client_key()
        CLIENT_SECRET = trakt_secret()
        if CLIENT_SECRET in self.empty_setting_check:
            return self.no_secret_key()
        data = {
            "token": get_property("trakt_token"),
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
        }
        set_property("trakt_token", "")
        set_property("trakt_refresh", "")
        set_property("trakt_expires", "")
        set_setting("trakt_user", EMPTY_USER)
        set_setting("is_trakt_auth", "false")
        self.call_trakt("oauth/revoke", data=data, with_auth=False)
        notification(translation(90386), time=3000)


_LAZY_EXPORTS = {
    "_MediaLists": "lib.api.trakt.trakt_lists",
    "TraktMovies": "lib.api.trakt.trakt_lists",
    "TraktTV": "lib.api.trakt.trakt_lists",
    "TraktAnime": "lib.api.trakt.trakt_lists",
    "TraktCalendar": "lib.api.trakt.trakt_lists",
    "TraktLists": "lib.api.trakt.trakt_lists",
    "TraktScrobble": "lib.api.trakt.trakt_sync",
    "TraktCache": "lib.api.trakt.trakt_sync",
    "TraktSync": "lib.api.trakt.trakt_sync",
}


def _resolve_export(name):
    module = sys.modules.get(__name__)
    if module is not None and name in module.__dict__:
        return module.__dict__[name]
    return __getattr__(name)


def __getattr__(name):
    target_module = _LAZY_EXPORTS.get(name)
    if target_module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod = importlib.import_module(target_module)
    value = getattr(mod, name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_LAZY_EXPORTS))


class TraktAPI:
    def __init__(self):
        self.auth = TraktAuthentication()
        self.movies = _resolve_export("TraktMovies")()
        self.tv = _resolve_export("TraktTV")()
        self.anime = _resolve_export("TraktAnime")()
        self.lists = _resolve_export("TraktLists")()
        self.scrobble = _resolve_export("TraktScrobble")()
        self.sync = _resolve_export("TraktSync")()
        self.cache = _resolve_export("TraktCache")()
        self.calendar = _resolve_export("TraktCalendar")()


class ProviderException(Exception):
    def __init__(self, message, status_code=None, operation="read"):
        self.message = message
        self.status_code = status_code
        self.operation = operation
        self.user_message = (
            "Trakt is temporarily unavailable"
            if status_code in (500, 502, 503, 504)
            else "Trakt request failed"
        )
        super().__init__(self.message)
