import json
import os
import re
from urllib.parse import quote, unquote, urlsplit

from xbmc import executebuiltin
from xbmcplugin import setContent, setPluginCategory

from lib.db.pickle_db import PickleDatabase
from lib.cinema.frontend_contract import clean_title, history_rows, history_digest, parse_time, progress
from lib.cinema.history_visibility import file_owner, owner_visible, verified_local_bt, visible_history
from lib.domain.source_types import Indexer, IndexerType
from lib.utils.kodi.utils import (
    get_addon_handle,
    ADDON_PATH,
    add_directory_items_batch,
    apply_section_view,
    build_url,
    end_of_directory,
    make_list_item,
    notification,
    translation,
)


def _tr(po_id, zh_text):
    val = translation(po_id)
    if isinstance(val, str) and val and val != str(po_id):
        if re.findall(r'%[sdif%]', val) == re.findall(r'%[sdif%]', zh_text):
            return val
    return zh_text


def has_continue_watching_items():
    try:
        from lib.cinema.resume_timeline import has_destination
        return has_destination(lambda: _history_snapshot(PickleDatabase())[1])
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        # Keep the destination discoverable so it can show its unavailable
        # state. A broken optional history store must not break the root menu.
        return True


def _removal_digest(data, root):
    # Two private Kodi profiles can have the same guest epoch and even
    # identical copied history. A stale menu must not remove the other copy.
    if data.get('_bt_history_key'):
        return history_digest([str(root), data])
    return history_digest(data)


def remove_continue_watching_item(params):
    from lib.cinema.resume_timeline import notify_history_changed
    if params.get('history_id'):
        from lib.db.file_history import FileHistory
        files = FileHistory()
        try:
            current = files.get(params['history_id'])
            if history_digest(current) == params.get('digest') and owner_visible(file_owner(current), {}):
                if files.remove(params['history_id'], current):
                    notify_history_changed()
        except (OSError, ValueError, TypeError):
            notification(_tr(91215, '本地文件记录暂不可用'))
        executebuiltin('Container.Refresh')
        return
    if params.get('entries'):
        from bobbi_platform.paths import ProfileBinding
        binding = ProfileBinding()
        expected = json.loads(params['entries'])
        database = PickleDatabase()
        current = database.get_key('jt:lfh')
        removed = False
        candidates = ((key, current[key]) for key in expected if isinstance(current.get(key), dict))
        for (key, data), _ in visible_history(candidates):
            if _removal_digest(data, binding.root()) == expected[key]:
                database.delete_item_if('jt:lfh', key, data, commit=False)
                removed = True
        if not binding.is_current():
            return
        if database.commit() and removed and binding.is_current():
            notify_history_changed()
        executebuiltin('Container.Refresh')
        return
    if params.get("title") == "__all__":
        from lib.utils.general.utils import clear_continue_watching_history
        if clear_continue_watching_history():
            notification(translation(91001))
            executebuiltin("Container.Refresh")


def _source_label(data):
    """Best-effort human-readable source class for a stored playback payload."""
    indexer = data.get("indexer", "")
    name = data.get("name", "")
    if indexer in (Indexer.JACKGRAM, Indexer.TELEGRAM) or name in (
        Indexer.JACKGRAM,
        Indexer.TELEGRAM,
    ):
        return str(indexer or name)
    if data.get("indexer") == Indexer.EASYNEWS:
        return "Easynews"
    if data.get("debrid_type"):
        return str(data["debrid_type"])
    source_type = data.get("type", "")
    if source_type == IndexerType.STREMIO_DEBRID:
        return "Stremio"
    if source_type == IndexerType.DEBRID:
        return "Debrid"
    if source_type == IndexerType.TORRENT:
        return "Torrent"
    if source_type == IndexerType.DIRECT:
        return "Direct"
    if data.get("is_torrent") or data.get("magnet") or data.get("info_hash"):
        return "Torrent"
    return ""


def _source_kind(data):
    if data.get('prepared_resource_id') or data.get('direct_cloud_key') or '115' in str(data.get('indexer', '')):
        return _tr(91216, '网盘')
    label = _source_label(data)
    return _tr(91217, '种子') if label == 'Torrent' else _tr(91218, '直链') if label in ('Direct', 'Easynews') else _tr(91216, '网盘') if label else ''


def continue_action(params):
    from lib.navigation import _resume_search_params
    from lib.search import run_search_entry
    data = json.loads(params['data'])
    search = _resume_search_params(data, {})
    search['force_select'] = True
    run_search_entry(search)


def _resume_status(state):
    # The completion receipt travels with this provider result. No global
    # window flag can be overwritten by a late Home/Personal request.
    label = _tr(91219, '还没有在看的影片') if state == 'empty' else _tr(91220, '暂时无法读取观看记录')
    item = make_list_item(label=label)
    item.setProperty('Bobbi.Resume.State', state)
    from lib.cinema.frontend_contract import apply_rail_state
    apply_rail_state([('', item, False)], state, scope='local-profile')
    item.setProperty('IsPlayable', 'false')
    return ('', item, False)


def _native_paths(history):
    # Stock Kodi drops the query when remembering file settings. A different
    # hash or index can therefore share this key even on a hidden history row.
    from collections import Counter
    return Counter(unquote(url.partition('?')[0].partition('|')[0]).casefold()
                   for row in history.values() if isinstance(row, dict)
                   for url in (row.get('url'),) if isinstance(url, str) and '/stream/' in url)


def _direct_bt(key, data, paths):
    """Keep verified local BT stops on the same Player.play path as first use."""
    position, duration = data.get('current_time'), data.get('total_time')
    request = data.get('request_id')
    if (data.get('terminal_reason') != 'STOP' or data.get('completed') is not False
            or data.get('lifecycle_evidence') != 'standard-kodi-observation'
            or data.get('selection_policy') != 'exact' or not 0 < progress(data) < 100
            or type(position) not in (int, float) or type(duration) not in (int, float)
            or not 0 < position < duration < 864000
            or not isinstance(request, str) or not re.fullmatch('[a-f0-9]{32}', request)
            or data.get('_manual_subtitles') or data.get('subtitles_path')
            or not verified_local_bt(key, data)):
        return False
    from ipaddress import ip_address
    try:
        url = data['url']
        parsed = urlsplit(url)
        if (parsed.scheme not in ('http', 'https') or not parsed.port or '@' in parsed.netloc
                or not (parsed.hostname == 'localhost' or ip_address(parsed.hostname).is_loopback)):
            return False
        base = f'{parsed.scheme}://{parsed.netloc}/stream/{quote(data["torrent_path"])}'
        return (url == f'{base}?link={data["info_hash"]}&index={data["file_id"]}&play'
                and paths[unquote(base).casefold()] == 1)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _focused_bt(wanted):
    import xbmc
    item = 'Container(9810).ListItem.'
    return (get_addon_handle() < 0 and xbmc.getSkinDir() == 'skin.bobbi.cinema'
            and xbmc.getCondVisibility('Window.IsActive(home) + Control.HasFocus(9810) + !Container(9810).IsUpdating'
                                       ' + !System.HasVisibleModalDialog + !Player.HasMedia')
            and xbmc.getInfoLabel(item + 'Property(Bobbi.Resume.State)') == 'ready'
            and unquote(xbmc.getInfoLabel(item + 'FilenameAndPath')).startswith(
                'plugin://plugin.video.bobbi/?action=bobbi_resume_card&card=' + wanted + '&')
            and xbmc.getInfoLabel(item + 'Property(Bobbi.CardKey)') == wanted
            and xbmc.getInfoLabel(item + 'Property(Bobbi.Resume.HomeBT)') == wanted[7:])


def open_resume_card(params):
    """Read the current exact record, not a progress-bearing URL from yesterday."""
    from lib.cinema.focus_anchor import resume_key
    from bobbi_platform.paths import ProfileBinding
    home = 'home_bt' in params
    if home and (set(params) != {'action', 'home_bt'} or params.get('action') != 'bobbi_resume_card'
                 or not isinstance(params['home_bt'], str)):
        return
    wanted = 'resume:' + params['home_bt'] if home else params.get('card', '')
    if not isinstance(wanted, str) or not re.fullmatch('resume:[0-9a-f]{64}', wanted):
        return
    try:
        binding = ProfileBinding()
        if home and not _focused_bt(wanted):
            return
        history, rows = _history_snapshot(PickleDatabase())
        matches = [(key, data) for (key, data, _), _ in visible_history(rows)
                   if resume_key(data, root=binding.root()) == wanted]
        if home and (len(matches) != 1 or not _direct_bt(*matches[0], _native_paths(history))
                     or not _focused_bt(wanted)):
            return
        if not binding.is_current():
            matches = []
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        matches = []
    if len(matches) != 1:
        notification(_tr(91221, '记录已变化，请重新选择影片'))
        return
    action = dict(data=json.dumps(matches[0][1]), continue_watching='true')
    if params.get('choose_source') == 'true':
        return continue_action(action)
    if params.get('start_over') == 'true':
        action['start_over'] = 'true'
    from lib.navigation import play_media
    if home and not binding.is_current():
        return
    play_media(action)


def _series_browse_context(data):
    """A public work route, never a copy of a historical playback request."""
    if (data.get('mode') not in ('tv', 'show', 'tvshow', 'episode', 'anime')
            or not isinstance(data.get('ids', {}), dict)
            or not isinstance(data.get('tv_data'), dict)):
        return []
    from lib.cinema.frontend_contract import history_identity
    identity = history_identity(data)
    if identity[0] != 'tv' or identity[1] <= 0 or identity[3] <= 0:
        return []
    url = build_url('show_tmdb_item', id=identity[1], mode='tv', media_type='tv',
                    title=clean_title(data.get('title')))
    return [(_tr(91222, '查看全剧分集'), 'ActivateWindow(Videos,{},return)'.format(url))]


def _history_snapshot(database):
    # Both namespaces share one atomic read. Compatibility adapters exposing
    # only the legacy interface continue to provide ordinary title history.
    if not hasattr(database, 'get_keys_checked'):
        history = database.get_key_checked('jt:lfh')
        return history, history_rows(history.items(), parse_time)
    from datetime import datetime
    from lib.db.file_history import FileHistory, KEY
    values = database.get_keys_checked(('jt:lfh', KEY))
    history = values.get('jt:lfh') or {}
    items = history_rows(history.items(), parse_time)
    unavailable = False
    try:
        files = FileHistory.read_rows(values.get(KEY))
    except (ValueError, TypeError):
        files, unavailable = [], True
    for row in files:
        items.append([row['id'], dict(_file_record=row), []])
    if files:  # history_rows already orders title records; only a mixed timeline needs merging.
        items.sort(key=lambda row: (datetime.fromtimestamp(row[1]['_file_record']['updated_at'])
                   if '_file_record' in row[1] else parse_time((row[0], row[1]))), reverse=True)
    if unavailable:
        items.append(['', {'_file_unavailable': True}, []])
    return history, items


def _file_item(record, link=None):
    from lib.cinema.frontend_contract import personal_file_projection
    from bobbi_platform.pan_accounts import ALL_NAMES as NAMES
    display = personal_file_projection(record, NAMES)
    from bobbi_core.server_ref import resumable, verified_resume_record
    start_only = not resumable(record['file_ref']) and not verified_resume_record(record)
    if start_only:
        display.update(state='start_only', detail=_tr(91223, '历史进度仅供查看 · 从头播放'))
    item = make_list_item(label=display['title'])
    item.setArt({'icon': os.path.join(ADDON_PATH, 'resources', 'img', 'history.png')})
    if display['percent'] is not None:
        item.setProperty('PercentPlayed', str(display['percent']))
    else:
        item.setProperty('Bobbi.File.Duration', 'unknown')
    item.setProperty('Bobbi.SourceKind', display['source'] + ' · ' + display['kind'])
    item.setProperty('Bobbi.Resume.State', 'ready')  # Existing navigation availability, not a resume promise.
    item.setProperty('Bobbi.Rail.State', 'ready')
    item.setProperty('Bobbi.CardKey', 'file:' + record['id'])
    item.setProperty('node.visible', 'String.IsEqual(Window(Home).Property(%s),%s)' % file_owner(record))
    item.setProperty('Bobbi.File.State', display['state'])
    item.setProperty('Bobbi.File.ResumeDetail', display['detail'])
    if start_only:
        item.setLabel2(display['detail'])
    item.setProperty('IsPlayable', 'false')
    if link and link.get('entity_id') == record['id'] and link.get('parent_entity_id'):
        from lib.utils.views.personal_catalog import route, scope_params
        from bobbi_core.catalog_display import file_description
        target = route(action='personal_catalog', view='files', parent_entity_id=link['parent_entity_id'],
                       **scope_params(link['expected']))
        item.setProperty('Bobbi.Catalog.Variants', target)
        detail = ' · '.join(filter(None, [link.get('work_title'),
            file_description(link, record['position'], record['duration'])]))
        if start_only:
            detail += ' · ' + display['detail']
        item.setLabel2(detail)
        item.setProperty('Bobbi.File.ResumeDetail', detail)
        item.addContextMenuItems([(_tr(91224, '查看此作品的文件版本'), 'ActivateWindow(Videos,"' + target + '",return)')])
    item.addContextMenuItems([
        (_tr(91225, '从头播放'), 'RunPlugin({})'.format(build_url('pan_history_play', history_id=record['id'], start_over='true'))),
        (_tr(91226, '从继续观看中移除'), 'RunPlugin({})'.format(build_url('remove_continue_watching',
            history_id=record['id'], digest=history_digest(record)))),
    ])
    return build_url('pan_history_play', history_id=record['id'],
                     **({'start_over': 'true'} if start_only else {})), item, False


def show_continue_watching(params=None):
    """Publish local history and server bookmarks once, using one profile binding."""
    from contextlib import closing
    from lib.cinema.resume_timeline import ResumeListing
    params = params or {}
    handle = get_addon_handle()
    try:
        listing = ResumeListing(params, handle, add_directory_items_batch, end_of_directory)
    except (OSError, RuntimeError, ValueError):
        import xbmcplugin
        xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return
    with closing(listing):
        if listing.delivery.cancelled():
            return
        setPluginCategory(handle, translation(90200))
        setContent(handle, "videos")
        if not listing.delivery.cancelled():
            _render_listing(params, listing)


def _render_listing(params, listing):
    preview = params.get('resume_preview') == 'true'
    rail = params.get('rail') == 'continue_watching'
    per_page = 1 if preview else 20 if rail else 10
    try:
        page = 1 if preview or rail else max(1, min(10000, int(params.get('page', 1))))
    except (TypeError, ValueError):
        page = 1
    history, filtered_items, unavailable = {}, [], False
    if listing.local:
        try:
            history, filtered_items = _history_snapshot(PickleDatabase())
        except (OSError, ValueError, TypeError, AttributeError):
            unavailable = True
    start = (page - 1) * per_page
    page_cards = listing.page(filtered_items, parse_time, start, per_page if preview or rail else per_page + 1)
    if listing.delivery.cancelled():
        return
    has_next = len(page_cards) > per_page
    if has_next:
        page_cards.pop()
    directory_items = []
    home_bt = {}
    native_paths = _native_paths(history) if rail and not preview else None
    if not page_cards and unavailable and not (rail or preview):
        if getattr(listing.xbmc, 'getSkinDir', lambda: '')() == 'skin.bobbi.cinema':
            listing.empty_state = 'history_error'
        else:
            directory_items.append(_resume_status('error'))
    if not page_cards and (rail or preview):
        server = listing.server.outcome if listing.server is not None else None
        state = 'error' if unavailable or server == 'unavailable' else 'empty'
        url, card, _ = _resume_status(state)
        if rail:
            if state == 'error':
                card.setProperty('Bobbi.Resume.Action', 'retry')
                url = build_url('bobbi_retry_rail', rail='continue_watching')
            elif listing.server and listing.server.cache is not None and listing.server.cache.sources:
                # A configured server with no current progress is still usable.
                # Opening its library must not wait for a resume refresh.
                card.setProperty('Bobbi.Resume.Action', 'library')
                url = 'plugin://plugin.video.bobbi.library/'
            else:
                card.setProperty('Bobbi.Resume.Action', 'add')
                url = build_url('bobbi_add_source')
        directory_items.append((url, card, url == 'plugin://plugin.video.bobbi.library/'))

    for entry, link in page_cards:
        if listing.stopped():
            return
        if entry.remote:
            directory_items.append(entry.payload())
            continue
        (title, data, source_keys), rail_gate = entry.payload
        if data.get('_file_unavailable'):
            unavailable = make_list_item(label=_tr(91227, '个人文件观看记录暂不可用'))
            unavailable.setProperty('IsPlayable', 'false')
            unavailable.setProperty('Bobbi.Resume.State', 'error')
            unavailable.setProperty('Bobbi.Rail.State', 'error')
            if rail:
                unavailable.setProperty('Bobbi.Resume.Action', 'retry')
            directory_items.append((build_url('bobbi_retry_rail', rail='continue_watching')
                                    if rail else '', unavailable, False))
            continue
        if '_file_record' in data:
            directory_items.append(_file_item(data['_file_record'], link))
            continue
        # Display is a separate projection. Playback receives the original payload.
        # Retain release317's URL-decoding at the playback boundary.
        data = dict(data, title=unquote(data.get('title') or ''))
        tv_data = data.get('tv_data') or {}
        display = dict(data, title=clean_title(data.get('title')), continue_watching=True,
                       episode_title=tv_data.get('name', ''))
        display.update({k: tv_data[k] for k in ('season', 'episode') if k in tv_data})
        list_item = make_list_item(label=display['title'])
        list_item.setArt({'icon': os.path.join(ADDON_PATH, 'resources', 'img', 'magnet.png')})
        from lib.clients.tmdb.frontend_metadata import apply
        identifier = (data.get('ids') or {}).get('tmdb_id') or data.get('tmdb_id')
        apply(list_item, identifier, 'episode' if tv_data else 'movie', display)
        # UI-action rows own their resume/start-over flow. Native resume tags
        # inject duplicate context actions and can bypass source recovery.
        # Keep progress as display data; the original payload retains seconds.
        list_item.setProperty("PercentPlayed", str(round(progress(data))))
        list_item.setProperty('Bobbi.SourceKind', _source_kind(data))
        list_item.setProperty('Bobbi.Resume.State', 'ready')
        list_item.setProperty('Bobbi.Rail.State', 'ready')

        # This action may open the picker before any media is resolved.
        list_item.setProperty("IsPlayable", "false")
        card_key = ''
        if (data.get('file_identity') or data.get('prepared_resource_id') or data.get('video_context')
                or data.get('_bt_history_key')):
            from lib.cinema.focus_anchor import resume_key
            card_key = resume_key(data, root=listing.binding.root())
        if card_key and data.get('_bt_history_key'):
            # Keep the same account/profile fence on both BT context actions.
            restart = build_url('bobbi_resume_card', card=card_key, start_over='true')
            switch = build_url('bobbi_resume_card', card=card_key, choose_source='true')
        else:
            restart = build_url('play_media', data=json.dumps(data), start_over='true', continue_watching='true')
            switch = build_url('bobbi_continue_action', data=json.dumps(data))
        context_menu = [
            (_tr(91225, '从头播放'), 'RunPlugin({})'.format(restart)),
            (_tr(91228, '选择其他片源'), 'RunPlugin({})'.format(switch)),
        ]
        context_menu.extend(_series_browse_context(data))
        entries = {key: _removal_digest(history[key], listing.binding.root()) for key in source_keys}
        context_menu.append(
            (
                _tr(91226, '从继续观看中移除'),
                'RunPlugin({})'.format(build_url('remove_continue_watching', entries=json.dumps(entries))),
            )
        )
        # Whole-profile clearing includes private records hidden from a guest.
        if not (data.get('_bt_history_key') and data['_account'].get('authenticated') is False):
            context_menu.append(
                (
                    _tr(91229, '清空继续观看'),
                    f"RunPlugin({build_url('remove_continue_watching', title='__all__')})",
                )
            )
        list_item.addContextMenuItems(context_menu)

        if card_key:
            list_item.setProperty('Bobbi.CardKey', card_key)
            if (native_paths and re.fullmatch('resume:[0-9a-f]{64}', card_key)
                    and _direct_bt(title, data, native_paths)):
                home_bt[id(list_item)] = card_key[7:]
            # Keep public warming fields stable; this route uses only card to
            # re-read history and never trusts an external playback payload.
            url = build_url('bobbi_resume_card', card=card_key,
                            id=identifier, mode='tv' if tv_data else 'movies')
        else:
            url = build_url("play_media", data=json.dumps(data), continue_watching='true')
        if rail_gate:
            list_item.setProperty('node.visible', rail_gate)

        directory_items.append((url, list_item, False))

    if has_next:
        list_item = make_list_item(label=_tr(91255, "下一页"))
        list_item.setProperty("Bobbi.NextPage", "true")
        list_item.setArt({"icon": os.path.join(ADDON_PATH, "resources", "img", "nextpage.png")})
        filters = {name: '0' for name in ('local_resume', 'server_resume') if params.get(name) == '0'}
        directory_items.append((build_url('continue_watching_menu', page=page + 1, **filters), list_item, True))

    if rail:
        # Override every merged card after metadata projection. The skin can
        # receive only the locally computed digest, never a provider string.
        for _, item, _ in directory_items:
            item.setProperty('Bobbi.Resume.HomeBT', home_bt.get(id(item), ''))
    if listing.publish(directory_items) and not preview and not rail and listing.current():
        apply_section_view("view.history", content_type="videos")
