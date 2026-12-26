import logging
import os
import time

from .as_obj import AsObj
from .exceptions import TMDbException

try:
    from functools import lru_cache
except ImportError:
    from backports.functools_lru_cache import lru_cache

logger = logging.getLogger(__name__)


class TMDb:
    """Small, bounded TMDb transport shared by the bundled API objects.

    The original library cached an unlimited number of raw Response objects,
    issued requests without a timeout, and could sleep recursively for an
    unbounded provider reset interval.  On an always-on Android TV box that
    combination grows memory over time and lets metadata work compete with
    playback indefinitely.  This transport keeps the public API intact while
    bounding cache size, connection/read time, retries, and retry delay.
    """

    _session = None
    # Resource subclasses share the invocation's client configuration. Kodi
    # has many Python interpreters in one process, so never write os.environ.
    _config = {}

    REQUEST_CACHE_MAXSIZE = 128
    REQUEST_CACHE_TTL_SECONDS = 900
    REQUEST_TIMEOUT = (3.05, 8.0)
    MAX_GET_ATTEMPTS = 2
    MAX_RETRY_DELAY_SECONDS = 1.5
    RETRY_STATUS_CODES = frozenset((429, 500, 502, 503, 504))

    def __init__(self, obj_cached=True, session=None):
        if self.__class__._session is None or session is not None:
            if session is None:
                from bobbi_core import metadata_transport
                self.__class__._session = metadata_transport
            else:
                self.__class__._session = session
        self._base = "https://api.themoviedb.org/3"
        self._remaining = 40
        self._reset = None
        self.obj_cached = obj_cached

    @property
    def page(self):
        return self._config["page"]

    @property
    def total_results(self):
        return self._config["total_results"]

    @property
    def total_pages(self):
        return self._config["total_pages"]

    @property
    def api_key(self):
        return self._config.get("api_key", os.getenv("TMDB_API_KEY"))

    @api_key.setter
    def api_key(self, value):
        self._config["api_key"] = str(value)

    @property
    def proxies(self):
        return self._thaw_proxies(self._config.get("proxies"))

    @proxies.setter
    def proxies(self, value):
        if value is not None and not isinstance(value, dict):
            raise ValueError("TMDb proxies must be a dictionary or None")
        self._config["proxies"] = self._freeze_proxies(value)

    @property
    def language(self):
        return self._config.get("language") or os.getenv("TMDB_LANGUAGE") or "en-US"

    @language.setter
    def language(self, value):
        self._config["language"] = value

    @property
    def has_session(self):
        return bool(self._config.get("session_id"))

    @property
    def session_id(self):
        if not self.has_session:
            raise TMDbException(
                "Must Authenticate to create a session run Authentication(username, password)"
            )
        return self._config["session_id"]

    @session_id.setter
    def session_id(self, value):
        self._config["session_id"] = value

    @property
    def wait_on_rate_limit(self):
        return self._config.get("wait_on_rate_limit", True)

    @wait_on_rate_limit.setter
    def wait_on_rate_limit(self, value):
        self._config["wait_on_rate_limit"] = str(value) != "False"

    @property
    def debug(self):
        return self._config.get("debug", False)

    @debug.setter
    def debug(self, value):
        self._config["debug"] = str(value) == "True"

    @property
    def cache(self):
        return self._config.get("cache", True)

    @cache.setter
    def cache(self, value):
        self._config["cache"] = str(value) != "False"

    @staticmethod
    def _freeze_proxies(proxies):
        if not proxies:
            return None
        return tuple(sorted((str(key), str(value)) for key, value in proxies.items()))

    @staticmethod
    def _thaw_proxies(proxies):
        if not proxies:
            return None
        return dict(proxies)

    @classmethod
    def _retry_delay(cls, response, attempt):
        headers = getattr(response, "headers", {}) or {}
        raw_delay = headers.get("Retry-After")
        try:
            delay = float(raw_delay)
        except (TypeError, ValueError):
            delay = 0.25 * attempt
        return max(0.0, min(cls.MAX_RETRY_DELAY_SECONDS, delay))

    @classmethod
    def _request_with_bounds(cls, requester, method, url, data, json_payload, proxies):
        import requests
        method = str(method or "GET").upper()
        attempts = cls.MAX_GET_ATTEMPTS if method == "GET" else 1
        last_error = None

        for attempt in range(1, attempts + 1):
            try:
                response = requester(
                    method,
                    url,
                    data=data,
                    json=json_payload,
                    proxies=proxies,
                    timeout=cls.REQUEST_TIMEOUT,
                )
            except requests.RequestException as exc:
                last_error = exc
                stage = getattr(exc, 'metadata_stage', None)
                if attempt < attempts and stage not in ('CANCELLED', 'TIMEOUT', 'TLS', 'ORIGIN', 'PROXY_DISABLED'):
                    time.sleep(min(cls.MAX_RETRY_DELAY_SECONDS, 0.25 * attempt))
                    continue
                error = TMDbException("TMDb request failed after {} attempt(s){}".format(
                    attempt, ' [METADATA_' + stage + ']' if stage else ''))
                error.metadata_stage = stage
                raise error from None

            status_code = int(getattr(response, "status_code", 0) or 0)
            if status_code in cls.RETRY_STATUS_CODES and attempt < attempts:
                time.sleep(cls._retry_delay(response, attempt))
                continue

            try:
                response.raise_for_status()
            except requests.RequestException as exc:
                last_error = exc
                error = TMDbException("TMDb request failed with HTTP status {}".format(status_code or "unknown"))
                error.metadata_stage = 'HTTP_' + str(status_code or 0)
                raise error from None
            return response

        raise TMDbException(
            "TMDb request failed{}".format(
                " after a transport error" if last_error is not None else ""
            )
        )

    @staticmethod
    @lru_cache(maxsize=REQUEST_CACHE_MAXSIZE)
    def cached_request(method, url, data, json, proxies, cache_bucket):
        from bobbi_core.metadata_transport import request
        return TMDb._request_with_bounds(
            request,
            method,
            url,
            data,
            json,
            TMDb._thaw_proxies(proxies),
        )

    def cache_clear(self):
        return self.cached_request.cache_clear()

    @classmethod
    def reset(cls):
        """Drop credentials and cached responses before the next invocation."""
        cls._config.clear()
        cls.cached_request.cache_clear()

    def _request_obj(
        self,
        action,
        params="",
        call_cached=True,
        method="GET",
        data=None,
        json=None,
        key=None,
        add_lang=True,
    ):
        if self.api_key is None or self.api_key == "":
            raise TMDbException("No API key found.")

        if add_lang:
            url = "{}{}?api_key={}&{}&language={}".format(
                self._base,
                action,
                self.api_key,
                params,
                self.language,
            )
        else:
            url = "{}{}?api_key={}&{}".format(
                self._base,
                action,
                self.api_key,
                params,
            )

        method_upper = str(method or "GET").upper()
        can_cache = (
            self.cache
            and self.obj_cached
            and call_cached
            and method_upper == "GET"
            and data is None
            and json is None
        )
        if can_cache:
            req = self.cached_request(
                method_upper,
                url,
                None,
                None,
                self._freeze_proxies(self.proxies),
                int(time.monotonic() // self.REQUEST_CACHE_TTL_SECONDS),
            )
        else:
            req = self._request_with_bounds(
                self.__class__._session.request,
                method_upper,
                url,
                data,
                json,
                self.proxies,
            )

        headers = getattr(req, "headers", {}) or {}
        if "X-RateLimit-Remaining" in headers:
            try:
                self._remaining = int(headers["X-RateLimit-Remaining"])
            except (TypeError, ValueError):
                pass
        if "X-RateLimit-Reset" in headers:
            try:
                self._reset = int(headers["X-RateLimit-Reset"])
            except (TypeError, ValueError):
                pass

        try:
            payload = req.json()
        except (TypeError, ValueError):
            error = TMDbException("TMDb returned an invalid JSON response")
            error.metadata_stage = 'JSON'
            raise error from None

        for field in ("page", "total_results", "total_pages"):
            if field in payload:
                self._config[field] = str(payload[field])

        if self.debug:
            logger.info(payload)
            logger.info(self.cached_request.cache_info())

        if "errors" in payload:
            raise TMDbException(payload["errors"])
        if "success" in payload and payload["success"] is False:
            raise TMDbException(payload["status_message"])

        return AsObj(payload, key=key)
