"""Trakt media catalog charts, up-next derivation, calendar, and custom list operations."""
import contextlib
import datetime

from lib.api.trakt import trakt as _trakt
from lib.api.trakt.trakt_sync import _TraktWatchlistSyncMixin


class _MediaLists(_trakt.TraktBase):
    """Shared Trakt request shapes. Navigation owns the displayed category."""

    def _chart(self, page_no, key, route, **filters):
        cache_key = f"trakt_{self.mode}_{key}{page_no}_pagination_v2"
        return _trakt.lists_cache_object(self.get_trakt, cache_key, {
            "path": f"{self.media_type}/{route}",
            "params": {"limit": 20, **filters},
            "page_no": page_no,
            "return_pagination": True,
        })

    def trending(self, page_no):
        return self._chart(page_no, "trending_", "trending")

    def trending_recent(self, page_no):
        year = _trakt.get_datetime().year
        return self._chart(page_no, "trending_recent_", "trending", years=f"{year - 1}-{year}")

    def most_watched(self, page_no):
        return self._chart(page_no, "most_watched_", "watched/daily")

    def most_favorited(self, page_no):
        # The existing movie cache has no separator before its page number.
        key = "most_favorited" if self.mode == "movies" else "most_favorited_"
        return self._chart(page_no, key, "favorited/daily")

    def trakt_collection(self, page_no):
        return self.get_trakt({
            "path": f"sync/collection/{self.media_type}",
            "params": {"limit": 20, "extended": "full"},
            "page_no": page_no,
            "with_auth": True,
            "return_pagination": True,
        })

    def trakt_recommendations(self, media_type):
        string = f"trakt_recommendations_{media_type}"
        params = {
            "path": "/recommendations/%s",
            "path_insert": media_type,
            "with_auth": True,
            "params": {
                "limit": 50,
                "ignore_collected": "true",
                "ignore_watchlisted": "true",
            },
            "pagination": False,
        }
        return _trakt.lists_cache_object(self.get_trakt, string, params)


class TraktMovies(_MediaLists):
    mode, media_type = "movies", "movies"
    trakt_movies_trending = _MediaLists.trending
    trakt_movies_trending_recent = _MediaLists.trending_recent
    trakt_movies_most_watched = _MediaLists.most_watched
    trakt_movies_most_favorited = _MediaLists.most_favorited

    def trakt_movies_top10_boxoffice(self):
        string = "trakt_movies_top10_boxoffice"
        params = {"path": "movies/boxoffice", "pagination": False}
        return _trakt.lists_cache_object(self.get_trakt, string, params)

    def get_watched_movies(self):
        params = {
            "path": "sync/watched/movies",
            "with_auth": True,
            "pagination": False,
            "params": {"extended": "full"},
        }
        result = self.get_trakt(params)
        return result if isinstance(result, list) else None

    def trakt_movies_progress(self):
        try:
            result = _trakt.TraktScrobble().trakt_get_playback_progress("movies")
            return result if isinstance(result, list) else None
        except _trakt.ProviderException:
            raise
        except Exception:
            return None


class TraktTV(_MediaLists):
    mode, media_type = "tv", "shows"
    trakt_tv_trending = _MediaLists.trending
    trakt_tv_trending_recent = _MediaLists.trending_recent
    trakt_tv_most_watched = _MediaLists.most_watched
    trakt_tv_most_favorited = _MediaLists.most_favorited

    def get_watched_shows(self):
        params = {
            "path": "sync/watched/shows",
            "with_auth": True,
            "pagination": False,
            "params": {"extended": "full"},
        }
        result = self.get_trakt(params)
        return result if isinstance(result, list) else None

    @staticmethod
    def _parse_iso_date(value):
        if not value:
            return None
        try:
            return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except Exception:
            return None

    @staticmethod
    def _is_episode_aired(air_date, now_dt):
        if not air_date:
            return True
        now_date = now_dt.date() if hasattr(now_dt, "date") else now_dt
        try:
            return datetime.datetime.strptime(air_date, "%Y-%m-%d").date() <= now_date
        except ValueError:
            return True

    @staticmethod
    def _last_watched_episode(show_item):
        last_episode = None
        last_timestamp = None

        for season in show_item.get("seasons", []):
            season_number = season.get("number")
            if not season_number or season_number == 0:
                continue

            for episode in season.get("episodes", []):
                episode_number = episode.get("number")
                if not episode_number:
                    continue

                episode_key = (int(season_number), int(episode_number))
                watched_at = episode.get("last_watched_at") or show_item.get("last_watched_at")
                watched_dt = TraktTV._parse_iso_date(watched_at)

                if watched_dt:
                    if last_timestamp is None or watched_dt > last_timestamp:
                        last_timestamp = watched_dt
                        last_episode = episode_key
                elif last_episode is None or episode_key > last_episode:
                    last_episode = episode_key

        return last_episode, last_timestamp

    @staticmethod
    def _find_next_episode(fetcher, tmdb_id, starting_point, now_dt):
        if not tmdb_id or not starting_point:
            return None

        show_details = fetcher("tv_details", tmdb_id)
        total_seasons = getattr(show_details, "number_of_seasons", 0) or 0
        start_season, start_episode = starting_point

        for season_number in range(max(1, int(start_season)), int(total_seasons) + 1):
            season_details = fetcher("season_details", {"id": tmdb_id, "season": season_number})
            episodes = getattr(season_details, "episodes", []) or []
            for episode in episodes:
                episode_number = getattr(episode, "episode_number", 0) or 0
                if season_number == int(start_season) and episode_number <= int(start_episode):
                    continue

                air_date = getattr(episode, "air_date", None)
                if not TraktTV._is_episode_aired(air_date, now_dt):
                    continue

                return {
                    "season": season_number,
                    "number": episode_number,
                    "title": getattr(episode, "name", ""),
                    "first_aired": air_date,
                }

        return None

    @classmethod
    def _build_up_next_entries(
        cls, watched_shows, progress_items, fetcher=None, now_dt=None, hidden_items=None
    ):
        if fetcher is None:
            from lib.clients.tmdb.utils.utils import tmdb_get as fetcher

        now_dt = now_dt or _trakt.get_datetime(string=False)
        entries = []
        progress_by_show = {}
        hidden_items = hidden_items or []

        for item in progress_items or []:
            show = item.get("show", {})
            ids = show.get("ids", {})
            tmdb_id = ids.get("tmdb")
            episode = item.get("episode", {})
            if not tmdb_id or int(tmdb_id) in hidden_items or not episode:
                continue

            season_number = episode.get("season")
            episode_number = episode.get("number")
            if not season_number or int(season_number) == 0 or not episode_number:
                continue
            if not cls._is_episode_aired(episode.get("first_aired"), now_dt):
                continue

            progress_entry = {
                "type": "resume",
                "show": show,
                "episode": {
                    "season": season_number,
                    "number": episode_number,
                    "title": episode.get("title", ""),
                    "first_aired": episode.get("first_aired"),
                },
                "progress": item.get("progress", 0),
                "activity_at": item.get("paused_at") or "",
            }

            existing_entry = progress_by_show.get(int(tmdb_id))
            if existing_entry:
                existing_activity = existing_entry.get("activity_at", "")
                new_activity = progress_entry.get("activity_at", "")
                if (new_activity, progress_entry.get("progress", 0)) <= (
                    existing_activity,
                    existing_entry.get("progress", 0),
                ):
                    continue

            progress_by_show[int(tmdb_id)] = progress_entry

        entries.extend(progress_by_show.values())

        for show_item in watched_shows or []:
            show = show_item.get("show", {})
            ids = show.get("ids", {})
            tmdb_id = ids.get("tmdb")
            if not tmdb_id:
                continue

            tmdb_id = int(tmdb_id)
            if tmdb_id in progress_by_show or tmdb_id in hidden_items:
                continue

            last_episode, last_timestamp = cls._last_watched_episode(show_item)
            if not last_episode:
                continue

            next_episode = cls._find_next_episode(fetcher, tmdb_id, last_episode, now_dt)
            if not next_episode:
                continue

            entries.append(
                {
                    "type": "next",
                    "show": show,
                    "episode": next_episode,
                    "progress": 0,
                    "activity_at": last_timestamp.isoformat() if last_timestamp else "",
                }
            )

        return sorted(
            entries,
            key=lambda item: (
                1 if item.get("type") == "resume" else 0,
                item.get("activity_at", ""),
                item.get("progress", 0),
            ),
            reverse=True,
        )

    def trakt_get_hidden_items(self, section="progress_watched"):
        def _process(params):
            result = self.get_trakt(params)
            hidden = []
            if result:
                for item in result:
                    if item.get("type") == "show":
                        tmdb_id = item.get("show", {}).get("ids", {}).get("tmdb")
                        if tmdb_id:
                            hidden.append(int(tmdb_id))
            return hidden

        string = f"trakt_hidden_items_{section}"
        params = {
            "path": f"users/hidden/{section}",
            "params": {"limit": 1000},
            "with_auth": True,
            "pagination": False,
        }
        return _trakt.cache_trakt_object(_process, string, params, list, int)

    def trakt_up_next(self):
        watched_shows = self.get_watched_shows()
        progress_items = _trakt.TraktScrobble().trakt_get_playback_progress("episodes")
        hidden_items = self.trakt_get_hidden_items("progress_watched")
        return self._build_up_next_entries(watched_shows, progress_items, hidden_items=hidden_items)


class TraktAnime(_trakt.TraktBase):
    def _get_path_prefix(self, mode):
        return "movies" if mode == "movies" else "shows"

    def trakt_anime_trending(self, page_no, mode="tv"):
        path_prefix = self._get_path_prefix(mode)
        string = f"trakt_anime_trending_{mode}_{page_no}_pagination_v2"
        params = {
            "path": f"{path_prefix}/trending",
            "params": {"genres": "anime", "limit": 20},
            "page_no": page_no,
            "return_pagination": True,
        }
        return _trakt.lists_cache_object(self.get_trakt, string, params)

    def trakt_anime_trending_recent(self, page_no, mode="tv"):
        path_prefix = self._get_path_prefix(mode)
        current_year = _trakt.get_datetime().year
        years = f"{current_year - 1!s}-{current_year!s}"
        string = f"trakt_anime_trending_recent_{mode}_{page_no}_pagination_v2"
        params = {
            "path": f"{path_prefix}/trending",
            "params": {"genres": "anime", "limit": 20, "years": years},
            "page_no": page_no,
            "return_pagination": True,
        }
        return _trakt.lists_cache_object(self.get_trakt, string, params)

    def trakt_anime_most_watched(self, page_no, mode="tv"):
        path_prefix = self._get_path_prefix(mode)
        string = f"trakt_anime_most_watched_{mode}_{page_no}_pagination_v2"
        params = {
            "path": f"{path_prefix}/watched/daily",
            "params": {"genres": "anime", "limit": 20},
            "page_no": page_no,
            "return_pagination": True,
        }
        return _trakt.lists_cache_object(self.get_trakt, string, params)

    def trakt_anime_most_favorited(self, page_no, mode="tv"):
        path_prefix = self._get_path_prefix(mode)
        string = f"trakt_anime_most_favorited_{mode}_{page_no}_pagination_v2"
        params = {
            "path": f"{path_prefix}/favorited/daily",
            "params": {"genres": "anime", "limit": 20},
            "page_no": page_no,
            "return_pagination": True,
        }
        return _trakt.lists_cache_object(self.get_trakt, string, params)


class TraktCalendar(_trakt.TraktBase):
    def trakt_my_calendar(self, start_date, days):
        params = {
            "path": "calendars/my/shows/%s/%s",
            "path_insert": (start_date, days),
            "with_auth": True,
            "pagination": False,
            "params": {"extended": "full"},
        }
        return self.get_trakt(params)

    def trakt_all_shows_calendar(self, start_date, days):
        params = {
            "path": "calendars/all/shows/%s/%s",
            "path_insert": (start_date, days),
            "with_auth": True,
            "pagination": False,
            "params": {"extended": "full"},
        }
        return self.get_trakt(params)


class TraktLists(_TraktWatchlistSyncMixin):
    """Unified Trakt lists, favorites, comments, watchlist, collection, and history client."""

    def trakt_comments(self, media_type, tmdb_id, sort_type="likes", page_no=1):
        if media_type in ("movie", "movies"):
            media_type = "movies"
        else:
            media_type = "shows"

        trakt_id = self.get_trakt_id_by_tmdb(tmdb_id, media_type=media_type[:-1])
        if not trakt_id:
            return []

        params = {
            "path": f"{media_type}/%s/comments/%s",
            "path_insert": (trakt_id, sort_type),
            "with_auth": False,
            "params": {"limit": 20},
            "pagination": True,
            "page_no": page_no,
        }
        return self.get_trakt(params)

    def trakt_search_lists(self, search_title, page_no):
        def _process(dummy_arg):
            result = self.call_trakt(
                "search",
                params={
                    "type": "list",
                    "fields": "name, description",
                    "query": search_title,
                    "limit": 50,
                },
                pagination=True,
                page_no=page_no,
            )
            pagination = None
            if isinstance(result, tuple):
                result, pagination = result
            if not result:
                return [], pagination

            normalized = []
            for item in result:
                list_data = item.get("list", {})
                user_data = list_data.get("user", {}) or item.get("user", {}) or {}
                ids = list_data.get("ids", {})
                user_ids = user_data.get("ids", {})
                user_slug = (
                    user_ids.get("slug")
                    or user_data.get("username")
                    or list_data.get("username")
                    or ""
                )
                normalized.append(
                    {
                        "list_type": "search_lists",
                        "name": list_data.get("name", ""),
                        "description": list_data.get("description", ""),
                        "slug": ids.get("slug", ""),
                        "trakt_id": ids.get("trakt"),
                        "user_slug": user_slug,
                        "username": user_data.get("username", ""),
                        "item_count": list_data.get("item_count", 0),
                        "privacy": list_data.get("privacy", "public"),
                        "with_auth": False,
                        "can_like": True,
                    }
                )

            return normalized, pagination

        string = f"trakt_search_lists_{search_title}_{page_no}_pagination_v2"
        return _trakt.cache_object(_process, string, "dummy_arg", False, 4)

    def trakt_favorites(self, media_type):
        def _process(params):
            result = self.get_trakt(params)
            if not result:
                return []
            return [
                {
                    "media_ids": {
                        "tmdb": i[i["type"]]["ids"].get("tmdb", ""),
                        "imdb": i[i["type"]]["ids"].get("imdb", ""),
                        "tvdb": i[i["type"]]["ids"].get("tvdb", ""),
                    },
                    "title": i[i["type"]].get("title", ""),
                    "type": i["type"],
                }
                for i in result
            ]

        media_type = "movies" if media_type in ("movie", "movies") else "shows"
        string = f"trakt_favorites_{media_type}"
        params = {
            "path": "users/me/favorites/%s/%s",
            "path_insert": (media_type, "title"),
            "with_auth": True,
            "pagination": False,
        }
        return _trakt.cache_trakt_object(_process, string, params, list, dict)

    def get_trakt_list_contents(self, list_type, user, slug, with_auth, trakt_id=None, page_no=1):
        if trakt_id is None or (
            isinstance(trakt_id, str) and trakt_id.strip().lower() in ("", "none", "null")
        ):
            trakt_id = None

        def _process(params):
            result = self.get_trakt(params)
            pagination = None
            if isinstance(result, tuple):
                result, pagination = result
            if not result:
                return [], pagination
            items = [
                {
                    "media_ids": i[i["type"]]["ids"],
                    "title": i[i["type"]]["title"],
                    "type": i["type"],
                    "order": c,
                }
                for c, i in enumerate(result)
                if i["type"] in ("movie", "show")
            ]
            return items, pagination

        string = f"trakt_list_contents_{list_type}_{user}_{slug}_{trakt_id}_{page_no}"
        if list_type == "my_lists" and trakt_id:
            params = {
                "path": "users/me/lists/%s/items",
                "path_insert": trakt_id,
                "params": {"extended": "full"},
                "with_auth": True,
                "method": "sort_by_headers",
                "page_no": page_no,
                "return_pagination": True,
            }
        elif trakt_id:
            params = {
                "path": "lists/%s/items",
                "path_insert": trakt_id,
                "params": {"extended": "full"},
                "with_auth": with_auth,
                "method": "sort_by_headers",
                "page_no": page_no,
                "return_pagination": True,
            }
        else:
            params = {
                "path": "users/%s/lists/%s/items",
                "path_insert": (user, slug),
                "params": {"extended": "full"},
                "with_auth": with_auth,
                "method": "sort_by_headers",
                "page_no": page_no,
                "return_pagination": True,
            }
        return _trakt.cache_trakt_object(_process, string, params, tuple)

    def trakt_trending_popular_lists(self, list_type, page_no):
        _trakt.set_pluging_category(_trakt.translation(90072))
        string = f"trakt_{list_type}_user_lists_{page_no}_pagination_v2"
        params = {
            "path": "lists/%s",
            "path_insert": list_type,
            "params": {"limit": 50},
            "page_no": page_no,
            "return_pagination": True,
        }
        return _trakt.cache_object(self.get_trakt, string, params, False)

    def trakt_get_lists(self, list_type):
        def _process(params):
            result = self.get_trakt(params)
            if not result:
                return []

            normalized = []
            for item in result:
                list_data = item.get("list", item)
                user_data = list_data.get("user", {})
                ids = list_data.get("ids", {})
                user_ids = user_data.get("ids", {})
                user_slug = user_ids.get("slug") or user_data.get("username") or ""
                normalized.append(
                    {
                        "list_type": list_type,
                        "name": list_data.get("name", ""),
                        "description": list_data.get("description", ""),
                        "slug": ids.get("slug", ""),
                        "trakt_id": ids.get("trakt"),
                        "user_slug": user_slug,
                        "username": user_data.get("username", ""),
                        "item_count": list_data.get("item_count", 0),
                        "privacy": list_data.get("privacy", "public"),
                        "with_auth": True,
                        "can_delete": list_type == "my_lists",
                        "can_unlike": list_type == "liked_lists",
                    }
                )

            return normalized

        if list_type == "my_lists":
            string = "trakt_my_lists"
            path = "users/me/lists"
        elif list_type == "liked_lists":
            string = "trakt_liked_lists"
            path = "users/likes/lists"
        else:
            return []

        params = {
            "path": path,
            "params": {"limit": 1000},
            "pagination": False,
            "with_auth": True,
        }
        return _trakt.cache_trakt_object(_process, string, params, list, dict)

    def add_to_favorites(self, media_type, ids):
        response = self.call_trakt(
            "sync/favorites",
            data=self._list_item_payload(media_type, ids),
            with_auth=True,
            pagination=False,
        )
        _trakt.clear_trakt_favorites()
        return response

    def remove_from_favorites(self, media_type, ids):
        response = self.call_trakt(
            "sync/favorites/remove",
            data=self._list_item_payload(media_type, ids),
            with_auth=True,
            pagination=False,
        )
        _trakt.clear_trakt_favorites()
        return response

    def create_list(self, name, description="", privacy="private"):
        response = self.call_trakt(
            "users/me/lists",
            data={
                "name": name,
                "description": description,
                "privacy": privacy,
                "display_numbers": True,
                "allow_comments": True,
            },
            with_auth=True,
            pagination=False,
        )
        _trakt.clear_trakt_list_data("my_lists")
        _trakt.clear_trakt_list_contents_data("my_lists")
        return response

    def delete_list(self, trakt_id):
        response = self.call_trakt(
            f"users/me/lists/{trakt_id}",
            method="delete",
            with_auth=True,
            pagination=False,
        )
        _trakt.clear_trakt_list_data("my_lists")
        _trakt.clear_trakt_list_contents_data("my_lists")
        return response

    def like_list(self, user_slug, trakt_id):
        path = (
            f"users/{user_slug}/lists/{trakt_id}/like"
            if user_slug
            else f"lists/{trakt_id}/like"
        )
        response = self.call_trakt(
            path,
            data={},
            with_auth=True,
            pagination=False,
        )
        _trakt.clear_trakt_list_data("liked_lists")
        return response

    def unlike_list(self, user_slug, trakt_id):
        path = (
            f"users/{user_slug}/lists/{trakt_id}/like"
            if user_slug
            else f"lists/{trakt_id}/like"
        )
        response = self.call_trakt(
            path,
            method="delete",
            with_auth=True,
            pagination=False,
        )
        _trakt.clear_trakt_list_data("liked_lists")
        _trakt.clear_trakt_list_contents_data("liked_lists")
        return response

    def _list_item_payload(self, media_type, ids):
        media_key = "movies" if media_type in ("movie", "movies") else "shows"
        normalized_ids = _trakt.clean_ids(
            {
                "tmdb": ids.get("tmdb") or ids.get("tmdb_id"),
                "tvdb": ids.get("tvdb") or ids.get("tvdb_id"),
                "imdb": ids.get("imdb") or ids.get("imdb_id"),
            }
        )
        for key in ("tmdb", "tvdb"):
            if key in normalized_ids:
                with contextlib.suppress(TypeError, ValueError):
                    normalized_ids[key] = int(normalized_ids[key])

        payload = {media_key: [{"ids": normalized_ids}]}
        return payload

    def add_item_to_list(self, trakt_id, media_type, ids):
        response = self.call_trakt(
            f"users/me/lists/{trakt_id}/items",
            data=self._list_item_payload(media_type, ids),
            with_auth=True,
            pagination=False,
        )
        _trakt.clear_trakt_list_data("my_lists")
        _trakt.clear_trakt_list_contents_data("my_lists")
        return response

    def remove_item_from_list(self, trakt_id, media_type, ids):
        response = self.call_trakt(
            f"users/me/lists/{trakt_id}/items/remove",
            data=self._list_item_payload(media_type, ids),
            with_auth=True,
            pagination=False,
        )
        _trakt.clear_trakt_list_data("my_lists")
        _trakt.clear_trakt_list_contents_data("my_lists")
        return response

    def make_trakt_slug(self, name):
        import re

        name = name.strip()
        name = name.lower()
        name = re.sub("[^a-z0-9_]", "-", name)
        name = re.sub("--+", "-", name)
        return name
