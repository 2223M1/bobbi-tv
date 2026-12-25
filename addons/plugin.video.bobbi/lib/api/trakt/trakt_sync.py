"""Trakt watchlist/collection/history sync, scrobble, playback progress, and cache operations."""
import datetime
import math
import random
from typing import Any, Dict

from lib.api.trakt import trakt as _trakt


class _TraktWatchlistSyncMixin(_trakt.TraktBase):
    """Watchlist, collection, and watched-history sync operations mixed into TraktLists."""

    @staticmethod
    def _history_payload(media_type, season, episode, ids):
        if media_type in ("movie", "movies"):
            media_type_key = "movies"
            payload = {media_type_key: [{"ids": {"tmdb": int(ids["tmdb"])}}]}
        else:
            media_type_key = "shows"

            show_item: Dict[str, Any] = {"ids": {"tmdb": int(ids["tmdb"])}}

            if season:
                show_item["seasons"] = [{"number": int(season)}]

            if season and episode:
                show_item["seasons"] = [
                    {"number": int(season), "episodes": [{"number": int(episode)}]}
                ]

            payload = {media_type_key: [show_item]}

        return payload

    @staticmethod
    def _ids_match(candidate_ids, target_ids):
        for key in ("trakt", "tmdb", "tvdb", "imdb"):
            candidate = candidate_ids.get(key)
            target = target_ids.get(key) or target_ids.get(f"{key}_id")
            if candidate and target and str(candidate) == str(target):
                return True
        return False

    def get_collection_items(self, media_type):
        if media_type in ("movie", "movies"):
            path = "sync/collection/movies"
        else:
            path = "sync/collection/shows"
        return self.get_trakt(
            {
                "path": path,
                "with_auth": True,
                "pagination": False,
                "params": {"extended": "full"},
            }
        )

    def build_collection_remove_payload(self, media_type, ids):
        if media_type in ("movie", "movies"):
            return self._list_item_payload(media_type, ids)

        items = self.get_collection_items(media_type)
        if not items:
            return None

        for item in items:
            show = item.get("show") or item
            show_ids = show.get("ids", {})
            if not self._ids_match(show_ids, ids):
                continue

            payload = {"shows": [{"ids": _trakt.clean_ids(show_ids)}]}
            if show.get("title"):
                payload["shows"][0]["title"] = show.get("title")
            if show.get("year"):
                payload["shows"][0]["year"] = show.get("year")

            seasons = item.get("seasons", []) or []
            if seasons:
                payload["shows"][0]["seasons"] = []
                for season in seasons:
                    season_number = season.get("number")
                    if not season_number:
                        continue
                    season_payload = {"number": int(season_number)}
                    episodes = season.get("episodes", []) or []
                    if episodes:
                        season_payload["episodes"] = []
                        for episode in episodes:
                            episode_number = episode.get("number")
                            if episode_number:
                                season_payload["episodes"].append({"number": int(episode_number)})
                    payload["shows"][0]["seasons"].append(season_payload)
            return payload

        return None

    def trakt_watchlist(self, media_type):
        _trakt.kodilog("Fetching trakt watchlist")
        result = self.trakt_fetch_sorted_list("watchlist", media_type)
        _trakt.kodilog(f"Watchlist result: {result}", level=_trakt.xbmc.LOGDEBUG)
        return result

    def add_to_watchlist(self, media_type, ids):
        original_media_type = media_type
        if media_type in ("movie", "movies"):
            media_type = "movies"
        else:
            media_type = "shows"

        payload = self._list_item_payload(media_type, ids)

        result = self.call_trakt(
            "sync/watchlist",
            data=payload,
            with_auth=True,
            pagination=False,
        )
        _trakt.lists_cache.delete_prefix(
            "trakt_%s_watchlist_" % ("movies" if media_type == "movies" else "tv")
        )
        _trakt.clear_trakt_collection_watchlist_data("watchlist", original_media_type)
        return result

    def remove_from_watchlist(self, media_type, ids):
        original_media_type = media_type
        if media_type in ("movie", "movies"):
            media_type = "movies"
        else:
            media_type = "shows"

        payload = self._list_item_payload(media_type, ids)
        result = self.call_trakt(
            "sync/watchlist/remove",
            data=payload,
            with_auth=True,
            pagination=False,
        )
        _trakt.lists_cache.delete_prefix(
            "trakt_%s_watchlist_" % ("movies" if media_type == "movies" else "tv")
        )
        _trakt.clear_trakt_collection_watchlist_data("watchlist", original_media_type)
        return result

    def add_to_collection(self, media_type, ids, payload=None):
        original_media_type = media_type
        if media_type in ("movie", "movies"):
            media_type = "movies"
        else:
            media_type = "shows"

        payload = payload or self._list_item_payload(media_type, ids)

        result = self.call_trakt(
            "sync/collection",
            data=payload,
            with_auth=True,
            pagination=False,
        )
        _trakt.lists_cache.delete_prefix(
            "trakt_%s_collection_" % ("movies" if media_type == "movies" else "tv")
        )
        _trakt.clear_trakt_collection_watchlist_data("collection", original_media_type)
        return result

    def remove_from_collection(self, media_type, ids, payload=None):
        original_media_type = media_type
        if media_type in ("movie", "movies"):
            media_type = "movies"
        else:
            media_type = "shows"

        payload = payload or self._list_item_payload(media_type, ids)
        result = self.call_trakt(
            "sync/collection/remove",
            data=payload,
            with_auth=True,
            pagination=False,
        )
        _trakt.lists_cache.delete_prefix(
            "trakt_%s_collection_" % ("movies" if media_type == "movies" else "tv")
        )
        _trakt.clear_trakt_collection_watchlist_data("collection", original_media_type)
        return result

    def trakt_watched_history(self, media_type, page_no, sort_type="recent"):
        def _process(params, media_type):
            response = self.get_trakt(params)
            pagination = None
            if isinstance(response, tuple):
                response, pagination = response
            history = []
            if not response or not isinstance(response, (list, tuple)):
                return history, pagination
            if media_type == "movies":
                for item in response:
                    if item["type"] == "movie":
                        history.append(
                            {
                                "media_ids": item["movie"]["ids"],
                                "title": item["movie"]["title"],
                                "type": "movie",
                                "watched_at": item.get("watched_at"),
                            }
                        )
            elif media_type == "shows":
                for item in response:
                    if item["type"] == "episode":
                        history.append(
                            {
                                "media_ids": item["show"]["ids"],
                                "title": f"{item['show']['title']} - S{item['episode']['season']}E{item['episode']['number']} - {item['episode']['title']}",
                                "type": "show",
                                "watched_at": item.get("watched_at"),
                                "show_title": item["show"]["title"],
                                "ep_title": item["episode"]["title"],
                                "season": item["episode"]["season"],
                                "episode": item["episode"]["number"],
                            }
                        )
            # --- Sorting logic similar to trakt_fetch_sorted_list ---
            if sort_type == "recent":
                history.sort(key=lambda k: k.get("watched_at") or "", reverse=True)
            elif sort_type == "random":
                random.shuffle(history)
            elif sort_type is None:
                # Default: sort by watched_at descending
                history.sort(key=lambda k: k.get("watched_at") or "", reverse=True)
            return history, pagination

        if media_type in ("movie", "movies"):
            media_type = "movies"
        else:
            media_type = "shows"

        params = {
            "path": "sync/history/%s",
            "path_insert": media_type,
            "page_no": page_no,
            "with_auth": True,
            "return_pagination": True,
        }
        return _process(params, media_type)

    def mark_as_watched(self, media_type, season, episode, ids):
        payload = self._history_payload(media_type, season, episode, ids)

        _trakt.kodilog(f"Payload: {payload}")

        response = self.call_trakt(
            "sync/history",
            data=payload,
            with_auth=True,
            pagination=False,
        )

        if (
            response
            and isinstance(response, dict)
            and "added" in response
            and response["added"].get("movies", 0) == 0
            and response["added"].get("episodes", 0) == 0
        ):
            _trakt.notification(_trakt.translation(90387), time=3000)
        else:
            _trakt.notification(_trakt.translation(90388), time=3000)

        return response

    def mark_as_unwatched(self, media_type, season, episode, ids):
        payload = self._history_payload(media_type, season, episode, ids)
        return self.call_trakt(
            "sync/history/remove",
            data=payload,
            with_auth=True,
            pagination=False,
        )

    def trakt_fetch_sorted_list(self, list_type, media_type, sort_type=None, limit=None):
        data = self.trakt_fetch_watchlist(list_type, media_type)

        if sort_type == "recent":
            data.sort(key=lambda k: k["collected_at"], reverse=True)
        elif sort_type == "random":
            random.shuffle(data)
        elif sort_type is None and list_type == "watchlist":
            sort_order = _trakt.trakt_lists_sort_order("watchlist")
            if sort_order == 0:
                data = _trakt.sort_for_article(data, "title")
            elif sort_order == 1:
                data.sort(key=lambda k: k["collected_at"], reverse=True)
            else:
                data.sort(key=lambda k: k["released"], reverse=True)

        return data[:limit] if limit else data

    def trakt_fetch_watchlist(self, list_type, media_type):
        def _process(params):
            raw_data = self.get_trakt(params)
            if not raw_data:
                return []
            return [
                {
                    "media_ids": {
                        "tmdb": item[media_key]["ids"].get("tmdb", ""),
                        "imdb": item[media_key]["ids"].get("imdb", ""),
                        "tvdb": item[media_key]["ids"].get("tvdb", ""),
                    },
                    "title": item[media_key]["title"],
                    "collected_at": item.get(collected_at_key),
                    "released": item[media_key].get(release_date_key, default_release_date),
                }
                for item in raw_data
            ]

        if media_type in ("movie", "movies"):
            media_key = "movie"
            release_date_key = "released"
            collected_at_key = "listed_at"
            default_release_date = "2050-01-01"
        else:
            media_key = "show"
            release_date_key = "first_aired"
            collected_at_key = "listed_at"
            default_release_date = self.standby_date

        api_path = "sync/%s/%s?extended=full"

        params = {
            "path": api_path,
            "path_insert": (list_type, media_key),
            "with_auth": True,
            "pagination": False,
        }

        return _process(params)


class TraktScrobble(_trakt.TraktBase):
    @staticmethod
    def _scrobble_payload(data):
        from datetime import datetime as _dt

        from lib.utils.kodi.utils import ADDON_VERSION

        progress = data.get("progress", 0)
        if isinstance(progress, str):
            try:
                progress = float(progress)
            except ValueError:
                progress = 0.0

        payload: Dict[str, Any] = {
            "progress": progress,
            "app_version": ADDON_VERSION,
            "app_date": _dt.now().strftime("%Y-%m-%d"),
        }

        if data["mode"] == "movies":
            payload["movie"] = {"ids": {"tmdb": data["ids"]["tmdb_id"]}}
        elif data["mode"] == "tv":
            if data.get("tv_data") is None:
                return None
            payload["show"] = {"ids": {"tmdb": data["ids"]["tmdb_id"]}}
            payload["episode"] = {
                "season": data.get("tv_data").get("season"),
                "number": data.get("tv_data").get("episode"),
            }

        return payload

    def trakt_start_scrobble(self, data):
        payload = self._scrobble_payload(data)
        if payload is None:
            return

        self.call_trakt("scrobble/start", data=payload, with_auth=True)

    def trakt_pause_scrobble(self, data):
        payload = self._scrobble_payload(data)
        if payload is None or payload.get("progress", 0) < 1.0:
            return

        self.call_trakt("scrobble/pause", data=payload, with_auth=True)

    def trakt_stop_scrobble(self, data):
        _trakt.kodilog("Stopping scrobble")

        payload = self._scrobble_payload(data)
        if payload is None or payload.get("progress", 0) < 1.0:
            return

        self.call_trakt("scrobble/stop", data=payload, with_auth=True)

    def trakt_get_last_tracked_position(self, data):
        try:
            media_type = "movies" if data["mode"] == "movies" else "episodes"
            season = data.get("tv_data", {}).get("season")
            episode = data.get("tv_data", {}).get("episode")
            tmdb_id = data.get("ids", {}).get("tmdb_id")

            # Check local cache first
            if data["mode"] == "movies":
                cached_progress = _trakt.trakt_watched_cache.get_progress("movie", str(tmdb_id))
            else:
                cached_progress = _trakt.trakt_watched_cache.get_progress(
                    "episode", str(tmdb_id), season, episode
                )

            if cached_progress > 0:
                _trakt.kodilog(f"Trakt: Found cached resume point: {cached_progress}%")
                return cached_progress

            path = f"sync/playback/{media_type}"
            response = self.call_trakt(path, with_auth=True)
            if response:
                for item in response:
                    try:
                        if item["type"] == "movie":
                            trakt_tmdb = int(item["movie"]["ids"]["tmdb"])
                            local_tmdb = int(tmdb_id)
                            if trakt_tmdb == local_tmdb:
                                progress = item.get("progress", 0)
                                _trakt.kodilog(f"Trakt: Found cloud resume point for movie: {progress}%")
                                return progress
                        elif item["type"] == "episode":
                            trakt_tmdb = int(item["show"]["ids"]["tmdb"])
                            local_tmdb = int(tmdb_id)
                            # TV Show comparison logic
                            if (
                                trakt_tmdb == local_tmdb
                                and item["episode"]["season"] == int(season)
                                and item["episode"]["number"] == int(episode)
                            ):
                                progress = item.get("progress", 0)
                                _trakt.kodilog(f"Trakt: Found cloud resume point for episode: {progress}%")
                                return progress
                    except Exception:
                        continue

        except Exception as e:
            _trakt.kodilog(f"Trakt: Error fetching last tracked position: {e}")
            return 0.0

        return 0.0

    def trakt_get_playback_progress(self, media_type):
        # media_type: "movies" or "episodes"
        try:
            path = f"sync/playback/{media_type}"
            params = {
                "path": path,
                "params": {"limit": 1000},  # Safety limit
                "with_auth": True,
                "pagination": False,
            }
            result = self.get_trakt(params)
            return result if isinstance(result, list) else None
        except _trakt.ProviderException:
            raise
        except Exception as e:
            _trakt.kodilog(f"Error fetching playback progress: {e}")
            return None

    @staticmethod
    def _playback_positive_integer(value):
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if value > 0 else None

        if isinstance(value, str) and value.strip().isdigit():
            parsed = int(value.strip())
            return parsed if parsed > 0 else None
        return None

    @staticmethod
    def _playback_overview(*media):
        for entry in media:
            if not isinstance(entry, dict):
                continue
            overview = entry.get("overview")
            if isinstance(overview, str) and overview.strip():
                return overview.strip()
        return ""

    @staticmethod
    def _playback_non_negative_integer(value):
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if value >= 0 else None
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
        return None

    @staticmethod
    def _playback_is_iso8601_timestamp(value):
        if not isinstance(value, str) or value != value.strip() or "T" not in value:
            return False
        normalized = f"{value[:-1]}+00:00" if value.endswith("Z") else value
        try:
            datetime.datetime.fromisoformat(normalized)
        except ValueError:
            return False
        return True

    @classmethod
    def playback_item(cls, session):
        if not isinstance(session, dict):
            return None
        playback_id = cls._playback_positive_integer(session.get("id"))
        if isinstance(session.get("progress"), bool):
            return None
        try:
            progress = float(session.get("progress"))
        except (TypeError, ValueError):
            return None
        if not playback_id or not math.isfinite(progress) or progress <= 0 or progress >= 80:
            return None
        paused_at = session.get("paused_at")
        if not cls._playback_is_iso8601_timestamp(paused_at):
            return None

        if session.get("type") == "movie":
            movie = session.get("movie")
            ids = movie.get("ids") if isinstance(movie, dict) else None
            tmdb_id = cls._playback_positive_integer(ids.get("tmdb")) if isinstance(ids, dict) else None
            title = movie.get("title") if isinstance(movie, dict) else None
            if not tmdb_id or not isinstance(title, str) or not title.strip():
                return None
            item = {
                "query": title.strip(),
                "mode": "movies",
                "media_type": "movie",
                "ids": {"tmdb_id": tmdb_id},
                "tv_data": {},
                "trakt_playback_id": playback_id,
                "trakt_resume_progress": progress,
                "paused_at": paused_at,
            }
            item["overview"] = cls._playback_overview(movie)
            return item

        if session.get("type") != "episode":
            return None
        show, episode = session.get("show"), session.get("episode")
        ids = show.get("ids") if isinstance(show, dict) else None
        tmdb_id = cls._playback_positive_integer(ids.get("tmdb")) if isinstance(ids, dict) else None
        season = (
            cls._playback_non_negative_integer(episode.get("season"))
            if isinstance(episode, dict)
            else None
        )
        number = (
            cls._playback_positive_integer(episode.get("number"))
            if isinstance(episode, dict)
            else None
        )
        title = show.get("title") if isinstance(show, dict) else None
        if not tmdb_id or season is None or not number or not isinstance(title, str) or not title.strip():
            return None
        item = {
            "query": title.strip(),
            "mode": "tv",
            "media_type": "tv",
            "ids": {"tmdb_id": tmdb_id},
            "tv_data": {"name": episode.get("title", ""), "season": season, "episode": number},
            "trakt_playback_id": playback_id,
            "trakt_resume_progress": progress,
            "paused_at": paused_at,
        }
        item["overview"] = cls._playback_overview(episode, show)
        return item

    def get_playback(self):
        if not _trakt.is_trakt_auth():
            return []
        try:
            result = self.call_trakt(
                "sync/playback",
                params={"limit": 1000, "extended": "full"},
                with_auth=True,
                pagination=False,
            )
        except Exception as error:
            _trakt.kodilog(f"Trakt playback retrieval failed: {error}")
            return []
        if not isinstance(result, list):
            return []
        return [item for item in (self.playback_item(session) for session in result) if item]

    def delete_playback(self, playback_id):
        playback_id = self._playback_positive_integer(playback_id)
        if not playback_id or not _trakt.is_trakt_auth():
            return False
        if self.ensure_token_valid() is False:
            return False
        token = _trakt.get_property("trakt_token")
        if not token:
            return False
        headers = self._trakt_headers()
        headers["Authorization"] = f"Bearer {token}"
        try:
            response = _trakt.requests.delete(
                self.api_endpoint % f"sync/playback/{playback_id}", headers=headers, timeout=self.timeout
            )
        except _trakt.requests.RequestException as error:
            _trakt.kodilog(f"Trakt playback deletion failed: {error}")
            return False
        if response.status_code == 401:
            self._handle_unauthorized()
        if response.status_code != 204:
            _trakt.kodilog(f"Trakt playback deletion rejected (HTTP {response.status_code})")
            return False
        return True


class TraktCache(_trakt.TraktBase):
    def clear_all_trakt_cache_data(self):
        try:
            dbcon = _trakt.connect_database("trakt_db")
            for table in ("trakt_data", "progress", "watched", "watched_status"):
                dbcon.execute(_trakt.BASE_DELETE % table)
            dbcon.execute("VACUUM")
            return True
        except Exception:
            return False

    def clear_cache(self, cache_type):
        success = True
        if cache_type == "trakt":
            success = self.clear_all_trakt_cache_data()
        elif cache_type == "list":
            success = _trakt.lists_cache.delete_all_lists()
        if success:
            return success


class TraktSync(_trakt.TraktBase):
    def get_last_activities(self):
        return self.call_trakt(
            "sync/last_activities",
            with_auth=True,
            pagination=False,
        )
