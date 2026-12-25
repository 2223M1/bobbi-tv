import json
import re
import unicodedata
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlparse

from xbmc import LOGDEBUG
from xbmcgui import Dialog

from lib.db.cached import cache
from lib.domain.torrent import TorrentStream
from lib.jacktook.utils import kodilog
from lib.utils.debrid.debrid_utils import (
    get_debrid_direct_url,
    get_debrid_pack_direct_url,
    is_supported_debrid_type,
)
from lib.utils.debrid.debrid_utils import _is_torrent_ready_in_debrid
from lib.utils.general.utils import (
    DebridType,
    Indexer,
    IndexerType,
    Players,
    torrent_clients,
)
from lib.utils.kodi.logging import summarize_locator_for_log
from bobbi_core.pack_parser import (
    pack_scope_allows_transition,
    playback_pack_scope,
)
from lib.utils.kodi.utils import (
    execute_builtin,
    get_setting,
    is_elementum_addon,
    is_jacktorr_addon,
    is_bobbi_torrent_addon,
    is_torrest_addon,
    notification,
    translation,
)

_ELEMENTUM_MOVIE_FILE_SEPARATOR = r"[\s._'’\-]+"
_ELEMENTUM_MOVIE_ACCENT_CLASSES = {
    "a": r"[aàáâäãå]",
    "c": r"[cç]",
    "e": r"[eèéêë]",
    "i": r"[iìíîï]",
    "n": r"[nñ]",
    "o": r"[oòóôöõ]",
    "u": r"[uùúûü]",
    "y": r"[yýÿ]",
}


def _build_elementum_movie_file_match(title: Any) -> str:
    """Build a conservative filename regex for Elementum movie torrents.

    Elementum selects the first playable file matching ``file_match`` and falls
    back to its normal file picker when no file matches. Keep this deliberately
    strict so collection/trilogy torrents never auto-select from a vague title.
    """
    if not isinstance(title, str):
        return ""

    normalized = title.casefold().replace("œ", "oe").replace("æ", "ae")
    normalized = unicodedata.normalize("NFKD", normalized)
    normalized = "".join(
        char for char in normalized if not unicodedata.combining(char)
    )
    tokens = re.findall(r"[a-z0-9]+", normalized)

    # One-word/very short titles are too ambiguous for a first-match strategy.
    if len(tokens) < 2 or not any(len(token) >= 4 for token in tokens):
        return ""

    def token_pattern(token: str) -> str:
        return "".join(
            _ELEMENTUM_MOVIE_ACCENT_CLASSES.get(char, char) for char in token
        )

    return _ELEMENTUM_MOVIE_FILE_SEPARATOR.join(
        token_pattern(token) for token in tokens
    )


def resolve_playback_url(data: Dict[str, Any], *, playback_client=None) -> Optional[Dict[str, Any]]:
    if "_debrid_cloud_row" in data:
        from lib.clients.debrid.cloud_history import resolve_cloud_row
        url = resolve_cloud_row(data["_debrid_cloud_row"])
        if not url:
            return None
        data.update(url=url, transient_url=True)
        return data
    indexer_type: str = data.get("type", "")
    debrid_type: Any = data.get("debrid_type", "")
    is_pack: bool = data.get("is_pack", False)

    if indexer_type in [IndexerType.DIRECT, IndexerType.STREMIO_DEBRID]:
        if data.get("indexer") == Indexer.EASYNEWS:
            resolved_url = get_easynews_url(data)
            if resolved_url:
                data["url"] = resolved_url
                return data
            return None
        else:
            # Detect jackgram payload even when indexer is missing (e.g. navigation latest)
            indexer_val = data.get("indexer")
            name_val = data.get("name")
            is_jackgram = indexer_val in [Indexer.JACKGRAM, Indexer.TELEGRAM] or name_val in [
                Indexer.JACKGRAM,
                Indexer.TELEGRAM,
            ]
            if not is_jackgram:
                url_val = data.get("url", "")
                if "/dl?" in url_val and data.get("type") == IndexerType.DIRECT:
                    try:
                        host = str(get_setting("jackgram_host") or "")
                        if (host and host.rstrip("/") in url_val) or (
                            get_setting("jackgram_token") and name_val == "Telegram"
                        ):
                            is_jackgram = True
                    except Exception:
                        pass
            if is_jackgram:
                token = get_setting("jackgram_token", "")
                url = data.get("url", "")
                if token and "|Authorization=Bearer" not in url:
                    data["url"] = f"{url}|Authorization=Bearer {token}"
        return data

    if is_supported_debrid_type(debrid_type):
        debrid_url = get_debrid_url(data, debrid_type, is_pack)
        if debrid_url:
            return data
        return None

    if not isinstance(debrid_type, str):
        return None

    addon_url = get_torrent_url(data, playback_client=playback_client)
    if addon_url:
        data["url"] = addon_url
        return data
    return None


def resolve_failure_reason(data: Dict[str, Any]) -> str:
    """Best-effort reason for why resolve_playback_url() returned None.

    Never mutates ``data`` and never raises: it is only used for logging.
    """
    indexer_type: str = data.get("type", "")
    debrid_type: str = data.get("debrid_type", "")

    if indexer_type in [IndexerType.DIRECT, IndexerType.STREMIO_DEBRID]:
        if data.get("indexer") == Indexer.EASYNEWS:
            return "easynews_url_unresolved"
        if data.get("url"):
            return "none"
        return "missing_url"

    if is_supported_debrid_type(debrid_type):
        info_hash = data.get("info_hash", "")
        if not info_hash:
            return "debrid_missing_info_hash"
        if not _is_torrent_ready_in_debrid(debrid_type, info_hash):
            return "debrid_torrent_not_ready"
        return "debrid_link_unresolved"

    if data.get("is_torrent") or data.get("magnet") or data.get("info_hash"):
        return "torrent_client_unresolved"
    return "missing_url"


def get_easynews_url(data: Dict[str, Any]) -> Optional[str]:
    from lib.clients.easynews import Easynews

    try:
        user = str(get_setting("easynews_user"))
        password = str(get_setting("easynews_password"))
        timeout = int(get_setting("easynews_timeout", "10") or "10")
        client = Easynews(user, password, timeout, notification)
        return client.resolve_url(data.get("url", ""))
    except Exception as e:
        kodilog(f"Error resolving Easynews link: {e}")
        return None


def get_torrent_url(data: Dict[str, Any], client: str = "", *, playback_client=None) -> Optional[str]:
    magnet: str = data.get("magnet", "")
    url: str = data.get("url", "")
    mode: str = data.get("mode", "")
    ids: Any = data.get("ids", "")
    info_hash: str = data.get("info_hash", "")

    if not magnet and info_hash:
        from lib.utils.general.utils import info_hash_to_magnet

        magnet = info_hash_to_magnet(info_hash)

    if client:
        return get_torrent_url_for_client(magnet, url, mode, ids, client, data=data, playback_client=playback_client)

    if get_setting("torrent_enable"):
        return get_torrent_url_for_client(magnet, url, mode, ids, data=data, playback_client=playback_client)

    if data.get("is_torrent"):
        if data.get("selection_policy") == "exact":
            raise RuntimeError("No configured torrent playback client")
        selected_client = get_torrent_client_selection(magnet, url, mode, ids)
        if selected_client:
            return get_torrent_url_for_client(magnet, url, mode, ids, selected_client, data=data, playback_client=playback_client)
        else:
            raise TorrentException("No torrent client selected")
    return None


def get_torrent_url_for_client(
    magnet: str,
    url: str,
    mode: str,
    ids: Any,
    client: str = "",
    data: Optional[Dict[str, Any]] = None,
    *, playback_client=None,
) -> Optional[str]:
    torrent_client = client or str(get_setting("torrent_client"))
    if (data or {}).get('require_catalog_episode_binding') and torrent_client != Players.JACKTORR:
        raise TorrentException('This range requires the verified JackTorr exact playback route')
    if torrent_client in [Players.TORREST]:
        return get_torrest_url(magnet, url)
    elif torrent_client in [Players.ELEMENTUM]:
        return get_elementum_url(magnet, url, mode, ids, data=data)
    elif torrent_client in [Players.JACKTORR]:
        jacktorr_data = dict(data or {})
        jacktorr_data.pop("file_idx", None)
        jacktorr_data.pop("fileIdx", None)
        return get_jacktorr_url(magnet, url, data=jacktorr_data, playback_client=playback_client)
    else:
        raise TorrentException(f"Unknown torrent client selected: {torrent_client}")


def get_torrent_client_selection(magnet: str, url: str, mode: str, ids: Any) -> Optional[str]:
    chosen_client = Dialog().select(translation(90341), torrent_clients)
    if chosen_client < 0:
        return None
    return torrent_clients[chosen_client]


def get_debrid_url(
    data: Dict[str, Any], debrid_type: str, is_pack: bool
) -> Optional[Dict[str, Any]]:
    if is_pack and data.get("pack_info") and debrid_type in [DebridType.RD, DebridType.TB, DebridType.OC, DebridType.AD]:
        return get_debrid_pack_direct_url(debrid_type, data)
    else:
        return get_debrid_direct_url(debrid_type, data)


def get_elementum_url(
    magnet: str,
    url: str,
    mode: str,
    ids: Any,
    data: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    if not is_elementum_addon():
        if Dialog().yesno(
            translation(30252),
            translation(30254),
            yeslabel=translation(90605),
            nolabel=translation(90606),
        ):
            execute_builtin("InstallAddon(plugin.video.elementum)")
        else:
            notification(translation(30252))
            return None

    tmdb_id = ids.get("tmdb_id", "") if isinstance(ids, dict) else ""
    uri = url or magnet

    if not uri:
        raise TorrentException("No magnet or url found for Elementum playback")

    selection_params = ""
    tv_data = (data or {}).get("tv_data")
    if mode == "tv" and isinstance(tv_data, dict):
        season = tv_data.get("season")
        episode = tv_data.get("episode")
        if all(
            not isinstance(value, bool) and str(value).isdigit()
            for value in (tmdb_id, season, episode)
        ):
            selection_params = (
                f"&show={quote(str(tmdb_id))}"
                f"&season={quote(str(season))}"
                f"&episode={quote(str(episode))}"
            )
    elif mode in ("movie", "movies"):
        file_match = _build_elementum_movie_file_match((data or {}).get("title"))
        if file_match:
            selection_params = f"&file_match={quote(file_match)}"

    return (
        f"plugin://plugin.video.elementum/play?uri={quote(uri)}"
        f"&type={mode}&tmdb={tmdb_id}{selection_params}"
    )


def build_elementum_pack_next_playback(
    data: Dict[str, Any], next_tv_data: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Build resolved PlayNext data when the selected Elementum pack covers it."""
    if data.get("mode") != "tv" or not isinstance(next_tv_data, dict):
        return None

    ids = data.get("ids")
    current_tv_data = data.get("tv_data")
    if not isinstance(ids, dict) or not isinstance(current_tv_data, dict):
        return None

    tmdb_id = ids.get("tmdb_id")
    current_season = current_tv_data.get("season")
    next_season = next_tv_data.get("season")
    next_episode = next_tv_data.get("episode")
    values = (tmdb_id, current_season, next_season, next_episode)
    if not all(not isinstance(value, bool) and str(value).isdigit() for value in values):
        return None

    pack_scope = playback_pack_scope(data, current_season=current_season)
    if not pack_scope.get("is_pack"):
        kodilog(
            f"[PLAYNEXT] Elementum pack reuse rejected: "
            f"type={pack_scope.get('pack_type')}, reason={pack_scope.get('pack_reason')}"
        )
        return None
    if not pack_scope_allows_transition(pack_scope, current_season, next_season):
        kodilog(
            f"[PLAYNEXT] Elementum pack reuse rejected for season transition "
            f"S{current_season}->S{next_season}: type={pack_scope.get('pack_type')}, "
            f"seasons={pack_scope.get('pack_seasons')}"
        )
        return None

    current_url = str(data.get("url") or "")
    parsed = urlparse(current_url)
    if (
        parsed.scheme != "plugin"
        or parsed.netloc != "plugin.video.elementum"
        or parsed.path.rstrip("/") != "/play"
    ):
        return None

    uri_values = parse_qs(parsed.query).get("uri") or []
    uri = str(uri_values[0]) if uri_values else str(data.get("magnet") or "")
    if not uri:
        return None

    next_data = dict(data)
    next_data["tv_data"] = dict(next_tv_data)
    next_data["playnext_context"] = True
    next_data["is_pack"] = True
    next_data["pack_type"] = pack_scope["pack_type"]
    next_data["pack_seasons"] = pack_scope["pack_seasons"]
    next_data["pack_reason"] = pack_scope["pack_reason"]
    for key in (
        "autoplay",
        "current_time",
        "direct_play",
        "next_tv_data",
        "progress",
        "resume",
        "subtitles_path",
        "stream_subtitles",
        "total_time",
    ):
        next_data.pop(key, None)

    magnet = uri if uri.startswith("magnet:") else ""
    torrent_url = "" if magnet else uri
    next_data["url"] = get_elementum_url(
        magnet,
        torrent_url,
        "tv",
        ids,
        data=next_data,
    )
    return next_data


def _jacktorr_movie_binding(data, *, playback_client=None):
    if data.get('selection_policy') != 'exact' or data.get('mode') not in ('movie', 'movies'):
        return ''
    from lib.clients.tmdb.movie_years import cached_movie_identity
    from bobbi_core.movie_identity import evidence_status, make_binding
    catalog = cached_movie_identity((data.get('ids') or {}).get('tmdb_id'))
    if not catalog or not catalog['aliases']:
        kodilog('Movie year gate: unknown reason=catalog_year_unavailable')
        return ''
    status = evidence_status([data.get('source_title', '')], catalog['aliases'],
                             catalog['evidence'], catalog['tmdb_id'])
    kodilog('Movie year gate: {status} reason={reason}'.format(**status))
    if status['status'] == 'conflict':
        raise TorrentException('片源明确标注的发行年份与所选电影不符，请换一个片源')
    from bobbi_core.playback_request import unavailable
    snapshot = (unavailable() if playback_client is None else playback_client).owned_state(data.get('request_id'))
    binding = make_binding(catalog['evidence'], catalog['tmdb_id'], catalog['aliases'],
                           data.get('request_id'), snapshot['desired']['selection_identity'])
    return json.dumps(binding, ensure_ascii=False, separators=(',', ':')) if binding else ''


def _jacktorr_cached_tv_identity(ids, diagnostic=None, require_anime=False):
    """Read only the existing validated cache; resolving must not fetch TMDb."""
    import time
    from lib.clients.tmdb.detail_cache import STALE, valid
    from lib.api.tmdbv3api.as_obj import AsObj
    from lib.api.tmdbv3api.tmdb import TMDb
    from bobbi_core.episode_identity import catalog_identity
    diagnostic = diagnostic if type(diagnostic) is dict else None
    if diagnostic is not None:
        diagnostic.update(catalog_status='invalid_id', catalog_locales=[],
                          catalog_lookups=0, catalog_alias_count=0)
    tmdb_id = (ids or {}).get('tmdb_id')
    if isinstance(tmdb_id, bool) or not str(tmdb_id).isdigit() or int(tmdb_id) <= 0:
        return None
    candidates = []
    try:
        # Both ID types occur in existing cache keys. Read both before choosing:
        # a still-valid legacy int key must not mask an upgraded string key.
        # This remains two local reads only, never network/source-title repair.
        for identifier in (int(tmdb_id), str(int(tmdb_id))):
            params = {'id': identifier}
            language = TMDb().language
            if diagnostic is not None:
                diagnostic['catalog_locales'].append(language if isinstance(language, str)
                    and re.fullmatch(r'[A-Za-z]{2,3}-[A-Za-z]{2,8}', language) else 'other')
                diagnostic['catalog_lookups'] += 1
            key = 'am6b_details283|' + json.dumps(['tv_details', params, language], sort_keys=True)
            record = cache.get(key=key)
            if diagnostic is not None:
                diagnostic['catalog_status'] = 'missing' if record is None else 'unusable'
            if (not isinstance(record, dict) or type(record.get('fetched')) not in (int, float)
                    or not 0 <= time.time() - record['fetched'] <= STALE):
                continue
            details = record.get('data')
            if isinstance(details, AsObj):
                details = details.to_dict()
            if valid('tv_details', params, details):
                catalog = catalog_identity(details, tmdb_id)
                if require_anime and (not catalog or type(catalog.get('year')) is not int
                        or not isinstance(details.get('genres'), list)
                        or not any(isinstance(row, dict) and row.get('id') == 16 for row in details['genres'])):
                    if diagnostic is not None:
                        diagnostic['catalog_status'] = 'missing_anime_identity'
                    continue
                if diagnostic is not None:
                    diagnostic['catalog_status'] = 'available' if catalog else 'no_aliases'
                if catalog:
                    alternatives = details.get('alternative_titles')
                    coverage = (2 if isinstance(alternatives, dict)
                        and isinstance(alternatives.get('results'), list) else
                        1 if record.get('tv_aliases_requested') is True else 0)
                    candidates.append((coverage, record['fetched'], catalog))
            elif diagnostic is not None:
                diagnostic['catalog_status'] = 'invalid_details'
    except (OSError, ValueError, TypeError, AttributeError):
        if diagnostic is not None:
            diagnostic['catalog_status'] = 'cache_error'
    if candidates:
        catalog = max(candidates, key=lambda row: row[:2])[2]
        if diagnostic is not None:
            diagnostic['catalog_status'] = 'available'
            diagnostic['catalog_alias_count'] = len(catalog['aliases'])
        return catalog
    return None


def _log_jacktorr_episode_binding(request_id, binding_present, binding, diagnostic):
    """Emit one bounded observation, never authority or a playback dependency."""
    try:
        request = request_id if isinstance(request_id, str) and len(request_id) == 32 and re.fullmatch(r'[0-9a-f]{32}', request_id) else ''
        kind = ('transport' if binding.get('version') == 1 else 'hash') if isinstance(binding, dict) else 'none'
        kodilog('[CINEMA-EPISODE-BINDING] ' + json.dumps(dict(
            schema=1, phase='producer', request=request, binding_present=binding_present,
            binding_kind=kind, catalog_status=diagnostic['catalog_status'],
            catalog_locales=diagnostic['catalog_locales'],
            catalog_lookups=diagnostic['catalog_lookups'],
            catalog_alias_count=diagnostic['catalog_alias_count']), separators=(',', ':')))
    except Exception:
        pass  # Diagnostics must not change the result of source resolution.


def _jacktorr_base32_transport_hash(info_hash, locator):
    """Recognize equivalent Base32 metadata without changing selection identity.

    This permits only a pending locator proof, not a verified content-hash
    proof. The consumer must still verify its hash and actual episode filename.
    """
    if (not isinstance(info_hash, str) or not re.fullmatch('[A-Za-z2-7]{32}', info_hash)
            or not isinstance(locator, str) or len(locator) > 16384
            or not locator.startswith('magnet:?')):
        return False
    import base64
    expected = base64.b32decode(info_hash.upper()).hex()
    try:
        topics = parse_qs(urlparse(locator).query, max_num_fields=64).get('xt', [])
    except ValueError:
        return False
    if len(topics) > 16:
        return False
    found = False
    for topic in topics:
        if not topic.lower().startswith('urn:btih:'):
            continue
        value = topic[9:]
        if re.fullmatch('[A-Za-z2-7]{32}', value):
            value = base64.b32decode(value.upper()).hex()
        elif re.fullmatch('[0-9a-fA-F]{40}', value):
            value = value.lower()
        else:
            return False
        if value != expected:
            return False
        found = True
    return found


def get_jacktorr_url(magnet: str, url: str, data: Optional[Dict[str, Any]] = None, *, playback_client=None) -> Optional[str]:
    restricted_range = bool((data or {}).get('require_catalog_episode_binding'))
    if restricted_range and ((data or {}).get('selection_policy') != 'exact'
            or (data or {}).get('mode') != 'tv' or not (data or {}).get('request_id')
            or not isinstance((data or {}).get('tv_data'), dict)
            or (data or {})['tv_data'].get('season') not in (1, '1')):
        raise TorrentException('This range requires a current exact TV request')
    kodilog(
        f"Preparing torrent URL with magnet={summarize_locator_for_log(magnet)!r}, url={summarize_locator_for_log(url)!r}, has_magnet={bool(magnet)}, has_url={bool(url)}",
        level=LOGDEBUG,
    )
    if (data or {}).get('selection_policy') != 'exact':
        raise RuntimeError('请返回选源页，重新选择此 BT 片源。')
    if not is_bobbi_torrent_addon():
        raise RuntimeError('BT 组件未安装或已禁用，请用波比 TV 完整安装包修复。')
    try:
        from bobbi_torrent.backend import load_config
        try:
            load_config()  # Pure first check; Android starts only in the selected owner.
        except RuntimeError as error:
            from bobbi_platform.android_engine import available
            if getattr(error, 'code', '') != 'TORRENT_BACKEND_NOT_CONFIGURED' or not available():
                raise
    except (ImportError, OSError, ValueError, RuntimeError):
        raise RuntimeError('尚未连接 BT 后台，请到“影院设置”的“BT 播放”中配置。') from None

    expected_file_param = ''
    if '_bt_next_selected' in (data or {}):
        from bobbi_torrent.resolver import checked_expected_file
        serialized = json.dumps(data['_bt_next_selected'], ensure_ascii=False, separators=(',', ':'))
        checked_expected_file(serialized)
        expected_file_param = '&expected_file=' + quote(serialized)

    movie_binding = _jacktorr_movie_binding(data or {}, playback_client=playback_client)
    _save_jacktorr_playback_metadata(magnet, data or {})
    poster = (data or {}).get("poster") or ""
    poster_param = f"&poster={quote(poster)}" if poster else ""
    title = (data or {}).get("title") or ""
    title_param = f"&title={quote(title)}" if title else ""
    # Preserve the actual selected release's season context, not the display title.
    release_title = (data or {}).get("source_title")
    release_param = (
        f"&release_title={quote(release_title)}"
        if isinstance(release_title, str) and 0 < len(release_title) <= 2048
        else ""
    )
    description = (data or {}).get("description") or ""
    description_param = f"&description={quote(description)}" if description else ""
    category = _get_jacktorr_category((data or {}).get("mode"))
    category_param = f"&category={quote(category)}" if category else ""
    tv_data = (data or {}).get("tv_data")
    if (data or {}).get('selection_policy') == 'exact':
        from lib.clients.tmdb.episode_order import selected_release_binding
        proof = selected_release_binding((data or {}).get('ids'), tv_data,
            (data or {}).get('info_hash'), (data or {}).get('source_title'))
        if proof:
            # Only transport numbers change; catalog/history identity stays put.
            tv_data = dict(tv_data, season=proof['season'], episode=proof['episode'])
            data['episode_binding'] = proof
    season_episode_param = ""
    if isinstance(tv_data, dict):
        season = tv_data.get("season")
        episode = tv_data.get("episode")
        if all(
            not isinstance(value, bool) and str(value).isdigit()
            for value in (season, episode)
        ):
            season_episode_param = f"&season={quote(str(season))}&episode={quote(str(episode))}"
    exact_params = ""
    if (data or {}).get("selection_policy") == "exact":
        request_id = str((data or {}).get("request_id", ""))
        exact_params = f"&selection_policy=exact&request_id={quote(request_id)}"
        binding = (data or {}).get("episode_binding")
        binding_present = False
        episode_diagnostic = dict(catalog_status='not_requested', catalog_locales=[],
                                  catalog_lookups=0, catalog_alias_count=0)
        if restricted_range:
            from bobbi_core.playback_request import unavailable
            from bobbi_core.episode_identity import bind_catalog_range_episode
            snapshot = (unavailable() if playback_client is None else playback_client).owned_state(request_id)
            catalog = _jacktorr_cached_tv_identity((data or {}).get('ids'), episode_diagnostic, require_anime=True)
            binding = bind_catalog_range_episode((data or {}).get('ids'), tv_data, request_id,
                snapshot['desired']['selection_identity'], magnet or url, (data or {}).get('info_hash'), catalog=catalog)
        elif (data or {}).get('mode') == 'tv':
            from bobbi_core.playback_request import unavailable
            from bobbi_core.episode_identity import (bind_transport_episode,
                bind_selected_episode, bind_catalog_episode)
            snapshot = (unavailable() if playback_client is None else playback_client).owned_state(request_id)
            selection_identity = snapshot['desired']['selection_identity']
            catalog = _jacktorr_cached_tv_identity((data or {}).get('ids'), episode_diagnostic)
            if selection_identity.startswith('bt:'):
                numbering = binding if isinstance(binding, dict) and 'version' not in binding else None
                if numbering is None:
                    numbering = bind_selected_episode((data or {}).get('ids'), tv_data, (data or {}).get('info_hash'))
                binding = bind_catalog_episode((data or {}).get('ids'), tv_data, request_id,
                    selection_identity, (data or {}).get('info_hash'), catalog, numbering) or binding
            elif not binding:
                binding = bind_transport_episode((data or {}).get('ids'), tv_data, request_id,
                    selection_identity, magnet or url, catalog=catalog)
                if binding is None:
                    binding = bind_catalog_episode((data or {}).get('ids'), tv_data, request_id,
                        selection_identity, '', catalog)
        if isinstance(binding, dict):
            serialized = json.dumps(binding, ensure_ascii=False, separators=(",", ":"))
            if len(serialized.encode("utf-8")) <= 2048:
                exact_params += "&episode_binding=" + quote(serialized)
                binding_present = True
        if restricted_range and (not binding_present or binding.get('candidate_scope') not in ('unscoped-range-v1', 'catalog-s1-explicit-v1')):
            raise TorrentException('This range has no complete catalogue-bearing episode proof')
        if (data or {}).get('mode') == 'tv':
            _log_jacktorr_episode_binding(request_id, binding_present, binding, episode_diagnostic)
        if movie_binding:
            exact_params += '&movie_binding=' + quote(movie_binding)
    exact_params += expected_file_param
    if magnet:
        _url = f"plugin://plugin.video.bobbi.torrent/play_magnet?magnet={quote(magnet)}{poster_param}{title_param}{description_param}{category_param}{season_episode_param}{release_param}{exact_params}"
    elif url:
        _url = f"plugin://plugin.video.bobbi.torrent/play_url?url={quote(url)}{poster_param}{title_param}{description_param}{category_param}{season_episode_param}{release_param}{exact_params}"
    else:
        kodilog("Torrent playback failed due to empty magnet and url", level=LOGDEBUG)
        raise TorrentException("No magnet or url found for torrent playback")
    return _url


def _get_jacktorr_category(mode: Any) -> Optional[str]:
    if not isinstance(mode, str):
        return None
    category = mode.strip().lower()
    if category == "movies":
        return "movie"
    return category if category in {"movie", "tv", "music", "other"} else None


def _save_jacktorr_playback_metadata(magnet: str, data: Dict[str, Any]) -> None:
    ids = data.get("ids") if isinstance(data.get("ids"), dict) else {}
    ids.get("imdb_id")
    mode = data.get("mode", "")
    tv_data = data.get("tv_data") or {}
    title = data.get("title", "")
    info_hash = data.get("info_hash", "")

    meta = {
        "title": title,
        "mode": mode,
        "ids": ids,
        "tv_data": tv_data,
    }

    hash_candidates = []
    if info_hash:
        hash_candidates.append(info_hash)
    if magnet:
        try:
            from lib.utils.general.utils import get_info_hash_from_magnet

            magnet_hash = get_info_hash_from_magnet(magnet)
            if magnet_hash and magnet_hash not in hash_candidates:
                hash_candidates.append(magnet_hash)
        except Exception as exc:
            kodilog(f"Failed to extract torrent playback metadata hash from magnet: {exc}")

    if not hash_candidates:
        kodilog("Torrent playback metadata not saved: no info_hash or magnet hash")
        return

    try:
        from lib.utils.torrent.torrserver_utils import save_torrent_meta

        for hash_candidate in hash_candidates:
            save_torrent_meta(hash_candidate, meta)
    except Exception as exc:
        kodilog(f"Failed to save torrent playback metadata: {exc}")


def get_torrest_url(magnet: str, url: str) -> Optional[str]:
    if not is_torrest_addon():
        if Dialog().yesno(
            translation(30250),
            translation(30256),
            yeslabel=translation(90605),
            nolabel=translation(90606),
        ):
            execute_builtin("InstallAddon(plugin.video.torrest)")
        else:
            notification(translation(30250))
            return None
    if magnet:
        _url = f"plugin://plugin.video.torrest/play_magnet?magnet={quote(magnet)}"
    elif url:
        _url = f"plugin://plugin.video.torrest/play_url?url={quote(url)}"
    else:
        raise TorrentException("No magnet or url found for Torrest playback")
    return _url


class TorrentException(Exception):
    def __init__(self, message: str, status_code: Optional[int] = None, error_content: Any = None):
        self.message = message
        self.status_code = status_code
        self.error_content = error_content
        details = f"{self.message}"
        if self.status_code is not None:
            details += f" (Status code: {self.status_code})"
        if self.error_content is not None:
            details += f"\nError content: {self.error_content}"
        super().__init__(details)
        notification(details)


def get_autoscrape_cache_key(id_value: Any, season: Any, episode: Any) -> str:
    """Build autoscrape cache key using as:{id}_{season}_{episode} format."""
    return f"as:{id_value}_{season}_{episode}"


def get_autoscrape_results_cache_key(id_value: Any, season: Any, episode: Any) -> str:
    """Build autoscrape results cache key using as_results:{id}_{season}_{episode} format."""
    return f"as_results:{id_value}_{season}_{episode}"


def cache_autoscrape_result(
    key: str, data: Dict[str, Any], ttl_hours: Optional[int] = None
) -> None:
    """Cache resolved playback data with a TTL (default from autoscrape_ttl setting)."""
    if ttl_hours is None:
        ttl_hours = int(get_setting("autoscrape_ttl", 4) or 4)
    from bobbi_core.search_completion import SearchResults
    if isinstance(data, SearchResults):
        ttl_hours = min(ttl_hours, max(0, 1800 - data.completion.snapshot_age) / 3600)
        if ttl_hours <= 0:
            return
    cache.set(key, data, expires=timedelta(hours=ttl_hours))


# Quality pattern -> label mapping, matching PreProcessBuilder.filter_by_quality().
# Keep in priority order: more specific patterns first.
_QUALITY_PATTERNS: List[Tuple[str, str]] = [
    ("2160", "[B][COLOR yellow]4k[/COLOR][/B]"),
    ("1080p", "[B][COLOR blue]1080p[/COLOR][/B]"),
    ("720p", "[B][COLOR orange]720p[/COLOR][/B]"),
    ("480p", "[B][COLOR orange]480p[/COLOR][/B]"),
]
_UNKNOWN_QUALITY_LABEL = "[B][COLOR yellow]N/A[/COLOR][/B]"


def _extract_quality_from_titles(results: List[TorrentStream]) -> None:
    """Mutate each result's quality field by matching patterns in the title."""
    for res in results:
        matched = False
        for pattern, label in _QUALITY_PATTERNS:
            if pattern in res.title:
                res.quality = label
                matched = True
                break
        if not matched:
            res.quality = _UNKNOWN_QUALITY_LABEL


def autoscrape_next_episode(
    item_data: Dict[str, Any],
    next_tv_data: Dict[str, Any],
    force: bool = False,
) -> None:
    """Background thread: search and cache the next episode.

    ``force`` is used after an explicit PlayNext click. It bypasses only the
    proactive pre-scrape setting; it does not enable global autoplay.
    """
    if not force and not get_setting("autoscrape_next_episode", False):
        return

    ids = item_data.get("ids")
    if not ids:
        return

    id_value = ids.get("original_id") or ids.get("imdb_id") or ids.get("tmdb_id")
    if not id_value:
        return

    season = next_tv_data.get("season")
    episode = next_tv_data.get("episode")
    if season is None or episode is None:
        return

    cache_key = get_autoscrape_cache_key(id_value, season, episode)
    results_cache_key = get_autoscrape_results_cache_key(id_value, season, episode)

    try:
        from lib.search import search_client

        raw_results = search_client(
            query=item_data.get("title", ""),
            ids=ids,
            mode=item_data.get("mode", ""),
            media_type=item_data.get("media_type", ""),
            rescrape=False,
            season=season,
            episode=episode,
            show_dialog=False,
            tv_data=next_tv_data,
        )

        if not raw_results:
            kodilog("Autoscrape: no results found")
            return

        if not get_setting("auto_play", False):
            results = raw_results
            cache_autoscrape_result(results_cache_key, results, ttl_hours=.5)
            kodilog(
                f"Autoscrape: cached processed results {results_cache_key} "
                f"({len(results)} sources)"
            )
            return

        results = raw_results
        _extract_quality_from_titles(results)
        cache_autoscrape_result(results_cache_key, results, ttl_hours=.5)
        kodilog(f"Autoscrape: cached results {results_cache_key} ({len(results)} sources)")

        # Apply auto_play heuristics to select best source
        preferred_quality = str(get_setting("auto_play_quality", "1080p"))
        quality_matches = [r for r in results if preferred_quality.lower() in r.quality.lower()]
        if not quality_matches:
            quality_matches = results

        selected_result = quality_matches[0]

        from lib.clients.catalog_providers import provider_for
        if provider_for(selected_result):
            # Keep the full candidate in as_results for normal selection.
            # No signed URL or discovery-only locator belongs in as_ playback
            # data; owner-bound same-version continuation has its own resolver.
            return

        playback_info = resolve_playback_url(
            data={
                "title": selected_result.title,
                "mode": item_data.get("mode", ""),
                "indexer": selected_result.indexer,
                "type": selected_result.type,
                "debrid_type": selected_result.debridType,
                "ids": ids,
                "info_hash": selected_result.infoHash,
                "url": selected_result.url,
                "tv_data": next_tv_data,
                "poster": item_data.get("poster"),
                "is_torrent": False,
            },
        )

        if not playback_info:
            kodilog("Autoscrape: failed to resolve playback URL")
            return

        if playback_info.get("transient_url"):
            return  # The next manual selection must renew the account-bound link.

        # Enrich with metadata needed for direct playback
        playback_info["ids"] = ids
        playback_info["tv_data"] = next_tv_data
        playback_info["mode"] = item_data.get("mode", "")
        playback_info["title"] = selected_result.title

        cache_autoscrape_result(cache_key, playback_info)
        kodilog(f"Autoscrape: cached next episode {cache_key}")
    except Exception as e:
        kodilog(f"Autoscrape: error during background scrape: {e}")
