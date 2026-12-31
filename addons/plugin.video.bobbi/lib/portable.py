"""Standard Kodi source picker using the same resolvers and resident lifecycle."""
from bobbi_platform.i18n import addon_po_string
from time import monotonic
from uuid import uuid4
import xbmc
import xbmcgui
from bobbi_platform.playback import (
    selected_identity,
    UnsupportedPlayback,
    compact_subtitle_data,
    compact_standard_register_data,
)
from bobbi_platform.kodi import standard_handoff
from bobbi_platform.onboarding import engine_message
from bobbi_platform.torrserver import TorrServerClient, TorrServerError, Cancelled, selected_magnet
from bobbi_platform.runtime import call

SELECTION = 'bobbi.portable_selection'
PICKER_FOCUS = 'Bobbi.SourcePicker.Focus'


def _transport(window):
    session = getattr(window, 'source_session', None)
    return getattr(session, 'indexed_transport', None) or getattr(window, '_picker_transport', None)


def remembered_choice(window, source=None):
    """One opaque, presentation-only cursor. Never persist a card or its URL."""
    session, transport = getattr(window, 'source_session', None), _transport(window)
    account = getattr(window, '_picker_account', None)
    if not session or not transport or account is None:
        return None
    try:
        from lib.cinema.focus_anchor import opaque
        binding = transport[0]
        if not binding or not binding.is_current():
            return None
        scope = opaque((str(binding.root()), account, session.media))
        home = xbmcgui.Window(10000)
        if source is not None:
            key = session.key(source)
            if len(key) == 64 and all(ch in '0123456789abcdef' for ch in key):
                home.setProperty(PICKER_FOCUS, scope + '.' + key)
        else:
            owner, _, key = home.getProperty(PICKER_FOCUS).partition('.')
            if owner == scope and len(key) == 64:
                return key
    except (AttributeError, OSError, ValueError, RuntimeError, TypeError):
        pass  # Focus never grants or blocks playback.
    return None


def _share_error_message(error, window, source):
    try:
        from bobbi_catalog.api import ShareError
        if isinstance(error, ShareError):
            from bobbi_core.share_failure import PERMANENT, failure_value, message
            session = getattr(window, 'source_session', None)
            if session is not None and error.code in PERMANENT:
                failure = failure_value(error)
                # A registration error has no resolver receipt. Never turn it
                # into a new verdict using an earlier card's account evidence.
                if 'share_state' in failure:
                    session.invalidate_share(session.epoch, source, error.code, state=failure['share_state'])
            return message(error.code)
    except ImportError:
        pass
    return None


def local_client():
    from bobbi_platform.paths import ProfileBinding
    from bobbi_platform.pairing import load, engine_document
    binding = ProfileBinding()
    path = binding.root().parent / 'plugin.video.bobbi.torrent' / 'backend.json'
    if path.exists() or path.is_symlink():
        from bobbi_torrent.backend import BackendError, load_config
        from bobbi_torrent.stock import ConfiguredMagnet
        try:
            config = load_config(path)
        except BackendError:
            raise UnsupportedPlayback('请在影院设置中检查 BT 连接。') from None
        binding.require_current()
        return ConfiguredMagnet(binding, config)
    pair = load(binding.root() / 'helper-pairing.json')
    binding.require_current()
    if pair is None:
        raise UnsupportedPlayback('请先在“影院设置”的“BT 播放”中连接本机助手。')
    return TorrServerClient(engine_document(pair))


def resolve_torrent(source, still_selected, information=None, force_picker=False):
    # An HTTP .torrent link is not silently fetched and added. A known exact
    # infohash is required, and every supplied magnet must agree with it.
    supplied = [value for value in (source.url, source.guid)
                if isinstance(value, str) and value.lower().startswith('magnet:')]
    for value in supplied:
        selected_magnet(source.infoHash, value)
    expected, magnet = selected_magnet(source.infoHash, supplied[0] if supplied else None)
    client = local_client()
    progress = xbmcgui.DialogProgress()
    progress.create('正在准备片源', '正在读取文件列表，按返回取消。')
    choosing = False
    evidence = None
    def cancelled():
        return not still_selected() or (not choosing and progress.iscanceled())
    def choose_file(files):
        nonlocal choosing, evidence
        if cancelled():
            return None
        import json
        from bobbi_core.file_evidence import PlayOnceAction
        from bobbi_core.torrent_selection import select_exact_file, play_once_candidates
        from bobbi_core.episode_identity import (bind_selected_episode,
            bind_catalog_episode, resolve_episode_binding, check_transport_episode_file)
        rows = [dict(id=f.id, path=f.path, length=f.size) for f in files]
        items = {f.id: f for f in files}
        releases = [getattr(source, 'title', '')]
        # Explicit pack browsing keeps its existing multi-file picker.
        context = information or {}
        tv = context.get('tv_data') or {}
        known_media = bool(tv or context.get('mode') in ('movies', 'movie'))
        if context.get('require_catalog_episode_binding') and not tv:
            raise ValueError('CATALOG_EPISODE_PROOF_REQUIRED')
        if known_media and not (force_picker and len(files) > 1):
            rid = context['request_id']
            season, episode = tv.get('season', ''), tv.get('episode', '')
            raw, movie = information.get('episode_binding') or '', None
            if tv:
                from lib.utils.player.utils import _jacktorr_cached_tv_identity
                catalog = _jacktorr_cached_tv_identity(information.get('ids'))
                numbering = json.loads(raw) if isinstance(raw, str) and raw else raw
                if not numbering or 'version' not in numbering:
                    numbering = numbering or bind_selected_episode(information.get('ids'), tv, expected)
                    raw = bind_catalog_episode(information.get('ids'), tv, rid,
                        'bt:' + expected, expected, catalog, numbering or None) or raw
                if isinstance(raw, dict):
                    raw = json.dumps(raw)
                if information.get('require_catalog_episode_binding') and not raw:
                    raise ValueError('CATALOG_EPISODE_PROOF_REQUIRED')
            else:
                from lib.clients.tmdb.movie_years import cached_movie_identity
                from bobbi_core.movie_identity import make_binding, file_identity_status
                catalog = cached_movie_identity((information.get('ids') or {}).get('tmdb_id'))
                if catalog:
                    movie = make_binding(catalog['evidence'], catalog['tmdb_id'], catalog['aliases'],
                                         rid, 'bt:' + expected)
            binding = resolve_episode_binding(raw, rid, 'bt:' + expected, expected, season, episode)
            rows = play_once_candidates(rows, season, episode, releases, rid, 'bt:' + expected,
                                        expected, raw, json.dumps(movie) if movie else '')
            try:
                matched = select_exact_file(rows, season, episode, releases[0], expected, binding)
                if tv:
                    check_transport_episode_file(raw, matched['path'], releases)
                else:
                    basename = matched['path'].replace('\\', '/').rsplit('/', 1)[-1]
                    if not movie or file_identity_status(movie, basename)['status'] == 'identity_insufficient':
                        raise ValueError('MOVIE_FILE_IDENTITY_UNRESOLVED')
                evidence = 'AUTO_VERIFIED_FILE'
                return items[matched['id']]
            except ValueError:
                pass  # Membership allows this play only; it never proves the episode.
        action = PlayOnceAction.for_candidates(rows)
        if action is PlayOnceAction.NO_MATCH:
            raise ValueError('NO_MATCHING_FILE_IN_SELECTED_SOURCE')
        if action is PlayOnceAction.USE_SOLE:
            row = rows[0]
        else:
            choosing = True
            progress.close()
            selected = xbmcgui.Dialog().select('选择要播放的文件', [row['path'] for row in rows])
            if type(selected) is not int or not 0 <= selected < len(rows):
                return None
            row = rows[selected]
        evidence = action.value
        return items[row['id']]
    try:
        result = client.select_source(expected, magnet=magnet, choose_file=choose_file,
            cancelled=cancelled, budget=30, recheck_files=lambda: evidence == 'SOLE_ELIGIBLE_FILE')
    finally:
        progress.close()
    identity = selected_identity('bt:' + result['info_hash'] + ':' + str(result['file_id']))
    # Only an already resolved single media file crosses the generic handoff.
    # Retain provenance separately; raw torrent/pack flags remain forbidden.
    details = {'url': result['url'], 'title': result['file_path'], 'resolved_backend': 'local_torrserver',
                      'info_hash': result['info_hash'], 'file_id': result['file_id'],
                      'source_title': getattr(source, 'title', result['file_path']),
                      'file_evidence': evidence, 'torrent_path': result['file_path']}
    if type(result.get('size')) is int and result['size'] > 0:
        details['_torrent'] = dict(info_hash=result['info_hash'],
            file=dict(id=result['file_id'], path=result['file_path'], length=result['size']))
    return identity, details


def search_visit_current(pump):
    # A replacement search claims the Home token before it takes the old
    # admission slot. A completed query or a closed picker alone remains valid.
    visit = getattr(pump, 'window_current', None)
    if visit is not None and not visit():
        return False
    check = getattr(pump, 'scope_current', None)
    return check is None or check()


def selection_current(window):
    """Query completion is not cancellation of a displayed source selection."""
    transport = _transport(window)
    if transport is not None and (not transport[0] or not transport[0].is_current()):
        return False
    return (search_visit_current(getattr(window, 'source_pump', None))
            and not getattr(getattr(window, 'source_session', None), 'cancelled', False))


def _control(window, action, body, *, timeout=None):
    deadline = None if timeout is None else monotonic() + timeout
    if not selection_current(window):
        raise Cancelled('SELECTION_CHANGED')
    transport = _transport(window)
    # Legacy dialogs without a search session keep their direct runtime path.
    invoke = transport[2] if transport is not None else call
    if deadline is None:
        reply = invoke(action, body)
    else:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError('Playback selection check expired')
        reply = invoke(action, body, timeout=remaining)
    if not selection_current(window):
        raise Cancelled('SELECTION_CHANGED')
    return reply


def _login_selected_share(window, source, provider, account):
    from bobbi_platform.playback_login import login_share
    session, transport = window.source_session, _transport(window)
    if transport is None or not transport[0] or not callable(transport[2]):
        return None
    request = window.item_information['request_id']
    epoch, key = session.epoch, session.key(source)
    if provider == 'sharelib':
        from bobbi_core.source_library import cancellation
        captured = getattr(window, '_catalog_source', None)
        if captured is None:
            return None
        revoked = cancellation(captured)
    else:
        from lib.clients.qqdocs_provider import enabled
        revoked = lambda: not enabled()

    def identity(card):
        return (card.guid, card.url, card.title, card.size) if card else None

    original = identity(source)

    def current():
        return (selection_current(window) and not window._source_closed.is_set()
                and window.source_session is session and session.confirmed == key
                and window.item_information.get('request_id') == request and not revoked()
                and identity(source) == original == identity(session.inspect(epoch, key)))

    return login_share(transport[0], transport[2], xbmcgui.Dialog(), request, account, current=current)


def offline_115_source(source):
    """A URL still needs its original bytes. A supplied magnet can go straight through."""
    from bobbi_core.jackett_protocol import normalize_btih
    from bobbi_core.public_torrent import download_origin, public_magnet_fields, restricted, selected_origin
    locators = (getattr(source, 'url', ''), getattr(source, 'guid', ''))
    origin = selected_origin(getattr(source, 'publicBtOrigin', ''), locators[0])
    indexer = getattr(source, 'indexer', '')
    metadata = getattr(source, 'stremioMetadata', None) or {}
    if (indexer in ('Jackett', 'AnimeGarden') and not origin or not isinstance(metadata, dict)
            or any(restricted(key, value) for key, value in metadata.items())
            or any(restricted(key, value) for key, value in getattr(source, '__dict__', {}).items())
            or any(metadata.get(key) for key in ('headers', 'proxyHeaders', 'proxy_headers', 'sources', 'trackers'))):
        raise ValueError('OFFLINE_ORIGIN_UNKNOWN')
    info_hash = normalize_btih(source.infoHash)
    if source.infoHash and not info_hash:
        raise ValueError('OFFLINE_SOURCE_INVALID')
    url = locators[0] or locators[1]
    if not isinstance(url, str):
        raise ValueError('OFFLINE_SOURCE_INVALID')
    magnets = [link for link in locators if isinstance(link, str) and link.lower().startswith('magnet:')]
    if magnets:
        from bobbi_torrent.torrent_identity import magnet_hash
        if not all(public_magnet_fields(magnet, from_feed=bool(origin)) for magnet in magnets):
            raise ValueError('OFFLINE_TRACKER_UNKNOWN')
        info_hash = info_hash or magnet_hash(magnets[0])
        for magnet in magnets:
            selected_magnet(info_hash, magnet)
        if url.lower().startswith('magnet:'):
            return info_hash, url, '', origin
    # A magnet GUID can constrain the expected hash of a download. It cannot
    # replace the selected URL or bypass its private flag and file table.
    if url.startswith(('https://', 'http://')):
        direct = download_origin(url)
        station = direct if direct or indexer != 'Jackett' else origin
        if not station:
            raise ValueError('OFFLINE_ORIGIN_UNKNOWN')
        return info_hash, '', url, station
    if info_hash and (not url or normalize_btih(url) == info_hash):
        return info_hash, selected_magnet(info_hash)[1], '', origin
    raise ValueError('OFFLINE_SOURCE_INVALID')


def _offline_choice(window, source):
    prepared = getattr(window, 'prepared_session', None)
    if prepared is None:
        return None, 'session_missing'
    if (getattr(source, 'type', None) != 'Torrent' or getattr(source, 'debridType', '')
            or getattr(source, 'preparedResourceId', '')):
        return None, 'source_type'
    try:
        metadata = getattr(source, 'stremioMetadata', None) or {}
        if not isinstance(metadata, dict):
            return None, 'file_index'
        from bobbi_core.public_torrent import download_origin, file_index, public_magnet_parameters
        from bobbi_torrent.stock import OfflineChoice, selected_source
        info_hash, magnet, url, origin = offline_115_source(source)
        index = file_index(metadata, {key:getattr(source,key,None) for key in ('fileIdx','file_idx')})
        if magnet:
            selections = [{'fileIdx':int(v)} for k,v in public_magnet_parameters(magnet, from_feed=bool(origin))
                          if k.lower() == 'so']
            index = file_index({'fileIdx':index}, *selections)
        account = prepared.account
        if account.get('authenticated') is not True:
            return None, 'guest'
        if account != getattr(window, '_picker_account', None):
            return None, 'picker_account'
        canonical = ''
        if url:
            for link in (url, getattr(source, 'guid', '')):
                station = download_origin(link)
                if station:
                    if (station != origin and not station.startswith('web-')) or canonical and canonical != selected_source(link):
                        return None, 'download_identity'
                    canonical = selected_source(link)
        # Only an established public feed reports the entire transfer size.
        # A Stremio videoSize can describe one episode in a much larger pack.
        size = getattr(source, 'size', 0) if magnet and origin else 0
        if type(size) is str and size.isascii() and size.isdecimal() and len(size) <= 19:
            size = int(size)
        if type(size) is not int or not 0 < size < 2**63:
            size = 0
        choice = OfflineChoice(selected_source(magnet or url, info_hash), info_hash, origin, canonical, size, index)
        return choice, 'download' if url else 'magnet'
    except (ImportError, AttributeError, TypeError, ValueError, OSError, RuntimeError) as error:
        if error.args == ('OFFLINE_ORIGIN_UNKNOWN',):
            return None, 'origin'
        if error.args == ('OFFLINE_TRACKER_UNKNOWN',):
            return None, 'trackers'
        return None, 'source_identity'


def _offline_candidate(window, source):
    return _offline_choice(window, source)[0]


def _offline_denial(status, account):
    if status.get('state') != 'RUNNING':
        return 'service'
    if status.get('account') != account:
        return 'service_account'
    dependency = status.get('dependency') or {}
    state = dependency.get('state')
    if dependency.get('ready') is not True or state not in (None, 'READY', 'CHECKING'):
        return {'ACCOUNT_MISMATCH': 'dependency_account', 'CHECKING': 'dependency_checking',
                'DEPENDENCY_UNAVAILABLE': 'dependency_unavailable'}.get(state, 'dependency_unknown')


def offline_115_available(window, source, *, selected=False):
    choice, reason = _offline_choice(window, source)
    available = retried = False
    if choice:
        try:
            prepared = window.prepared_session
            account = prepared.account
            if selected:
                from bobbi_core.prepared_retry import transient_read_failure
                # Only a real click can retry this read, sharing the original
                # 300 ms budget on the same Host. Never retry a denial or write.
                deadline = monotonic() + .3
                try:
                    status = prepared.call('ping', {}, timeout=.2)
                except OSError as error:
                    if (not transient_read_failure(error) or not selection_current(window)
                            or window.prepared_session is not prepared or _offline_candidate(window, source) != choice):
                        raise
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise
                    retried = True
                    status = prepared.call('ping', {}, timeout=min(.3, remaining))
                if monotonic() >= deadline:
                    raise TimeoutError()
            else:
                status = prepared.call('ping', {})
            denial = _offline_denial(status, account)
            available = denial is None
            reason = denial or reason
        except OSError as error:
            reason = 'ping_timeout' if isinstance(error, TimeoutError) else 'ping_transport'
        except (ImportError, AttributeError, TypeError, ValueError, RuntimeError):
            reason = 'ping_rejected'
    if selected:
        try:
            xbmc.log('[BOBBI-115-PICK] available={} reason={} retry={}'.format(
                int(available), reason, int(retried)), xbmc.LOGINFO)
        except (AttributeError, RuntimeError):
            pass
    return available


def _playing_request():
    from bobbi_platform.standard_subtitle_ui import request_id
    try:
        player = xbmc.Player()
        if player.isPlayingVideo():
            return request_id(player)
    except (AttributeError, RuntimeError, OSError, ValueError):
        return None  # A transition is not permission to stop another player.


def queue_selected(window, source, pack_select=False, subtitle_download=False, local_subtitle=None,
                   local_subtitle_origin='local', *, offline_115=False, local_bt=False, replace_request=None):
    closed = getattr(window, '_source_closed', None)
    if window._selection_locked or (closed is not None and closed.is_set()) or not selection_current(window):
        return
    window._selection_locked = True
    if replace_request is None and getattr(window, '_source_interacted', False):
        replace_request = _playing_request()
    window.item_information.pop('episode_binding', None)
    window.item_information.update(selection_policy='exact', request_id=uuid4().hex)
    try:
        account = _control(window, 'account_status', {})
        expected = getattr(window, '_picker_account', None)
        if expected is not None and account != expected:
            raise ValueError('PLAYBACK_ACCOUNT_CHANGED')
        selection_args = {}
        if (pack_select and not offline_115 and not local_bt and not subtitle_download and not local_subtitle
                and getattr(source, 'type', '') == 'Torrent'):
            offline_115 = offline_115_available(window, source, selected=True)
        if offline_115:
            choice = _offline_candidate(window, source)
            if subtitle_download or local_subtitle or local_bt or not choice:
                raise ValueError('OFFLINE_PLAYBACK_UNAVAILABLE')
            selection_args['offline_115'] = True
            if choice.selection_identity.startswith('transport:'):
                selection_args['offline_target'] = dict(selection_identity=choice.selection_identity,
                                                        info_hash=choice.info_hash)
            elif choice.release_bytes:
                selection_args['offline_target'] = dict(selection_identity=choice.selection_identity,
                    info_hash=choice.info_hash, release_bytes=choice.release_bytes)
        elif (getattr(source, 'type', '') == 'Torrent' and not getattr(source, 'debridType', '')
                and account.get('authenticated')):
            try:
                # The ordinary local path can build a magnet from an advertised
                # hash. It has not checked a URL's privacy flag.
                _, _, url, _ = offline_115_source(source)
                local_bt = local_bt or bool(url)
            except (ImportError, AttributeError, TypeError, ValueError, OSError, RuntimeError):
                # Local playback must not start automatic preparation of a private feed row.
                local_bt = True
        if local_bt:
            selection_args['local_bt'] = True
        if (account.get('authenticated') is False and getattr(window, '_source_interacted', False)
                and getattr(window, 'source_session', None) and not (pack_select or subtitle_download or local_subtitle)
                and str(getattr(source, 'guid', '')).startswith(('qqdocs:', 'sharelib:'))):
            from lib.clients.catalog_providers import provider_for
            provider = provider_for(source)
            if provider not in ('qqdocs', 'sharelib'):
                raise ValueError('PLAYBACK_SELECTION_CHANGED')
            result = _login_selected_share(window, source, provider, account)
            if not result:
                window._selection_locked = False
                return
            account, selection_args['after_login'] = result
        manual = None
        if local_subtitle:
            from bobbi_platform.standard_subtitle_ui import SelectedSubtitle
            manual = SelectedSubtitle(local_subtitle, local_subtitle_origin,
                                      window.item_information['request_id'], account)
        if replace_request:
            selection_args['replace_request'] = replace_request
        if closed is not None and closed.is_set():
            return
        selection = _control(window, 'standard_playback', dict(operation='select',
            request_id=window.item_information['request_id'], account=account, **selection_args))
        if not isinstance(selection, dict) or selection.get('request_id') != window.item_information['request_id']:
            raise ValueError('PLAYBACK_SELECTION_CHANGED')
        if closed is not None and closed.is_set():
            _control(window, 'standard_playback', dict(operation='cancel', request_id=selection['request_id']))
            return
        window.item_information['_account'] = account
    except (OSError, ValueError, RuntimeError):
        window._selection_locked = False
        window.last_error = ('字幕文件或播放选择已变化，请重新选择。' if local_subtitle
                             else '播放器尚未就绪，请稍后重试。')
        window.setProperty('playback_error', window.last_error)
        return
    xbmcgui.Window(10000).setProperty(SELECTION, window.item_information['request_id'])
    window._pending_selection = source
    window._standard_options = dict(pack_select=pack_select, subtitle_download=subtitle_download,
                                    manual=manual)
    if offline_115:
        window._standard_options['offline_115'] = True
        window._standard_options['offline_choice'] = choice
    if local_bt:
        window._standard_options['local_bt'] = True
    window.close()


def _provider_file(window, source, force_picker, current):
    from lib.clients.debrid.common import manual_file_choice, PackChoiceRequired
    from lib.gui.source_pack_select import choose_pack
    from lib.utils.debrid.debrid_utils import get_pack_info
    if not current():
        raise Cancelled('SELECTION_CHANGED')
    if force_picker:
        pack = get_pack_info(source.debridType, source.infoHash)
    else:
        try:
            with manual_file_choice(current):
                return window._ensure_playback_info(source)
        except PackChoiceRequired as choice:
            pack = choice.pack
    data, cancelled = choose_pack(source, pack, window.item_information, window.playback_client, current)
    if cancelled or not current():
        raise Cancelled('FILE_CHOICE_CANCELLED')
    return data


def _offline_failure(stage, error):
    """Report only fixed stages and categories. A URL can occur in any underlying exception."""
    from bobbi_core.preparation_client import VerificationFailed
    if type(error) is VerificationFailed:
        reason = error.reason
    elif isinstance(error, OSError):
        reason = 'timeout' if isinstance(error, TimeoutError) else 'transport'
    else:
        reason = 'invalid' if isinstance(error, ValueError) else 'unavailable'
    try:
        xbmc.log('[BOBBI-115-HANDOFF] stage={} reason={}'.format(stage, reason), xbmc.LOGWARNING)
    except (AttributeError, RuntimeError):
        pass
    from bobbi_platform.i18n import tr
    message = {
        'source': ('115 无法打开，请换源。', 'Cannot open on 115. Try another source.'),
        'verify': ('115 文件不可用，请换源。', 'File unavailable on 115. Try another source.'),
        'subtitle': ('字幕加载失败，请重试。', 'Cannot load subtitles. Try again.'),
        'register': ('无法播放，请重试。', 'Cannot start playback. Try again.'),
        'handoff': ('无法播放，请换源。', 'Cannot play. Try another source.'),
    }[stage]
    return tr(None, *message)


def _retry_allowed(window):
    options = getattr(window, '_standard_options', None)
    if options is None:
        return False  # A host without a recorded manual choice has no retry grant.
    session = getattr(window, 'source_session', None)
    return (getattr(session, 'retry_enabled', None) and getattr(window, '_source_interacted', False)
            and len(options.get('failed_sources', ())) < 3
            and not any(options.get(k) for k in ('offline_115', 'pack_select', 'manual', 'subtitle_download'))
            and not window.item_information.get('playnext_context'))


def _try_alternative(window, source, failure, monitor, still_selected, current_request):
    session = getattr(window, 'source_session', None)
    if not _retry_allowed(window) or not current_request():
        return None
    try:
        from lib.sources.one_retry import offer
        offered = offer(window, source, failure, monitor, still_selected)
        if not offered or not current_request():
            return None
        alternative, position, key = offered
        parent = window.item_information['request_id']
        account = window.item_information['_account']
        if (account != _control(window, 'account_status', {}) or not still_selected()
                or not session.retry_enabled()):
            return None
        # The resident atomically checks that the parent is still selected.
        # A newer play, stop or cancellation must win even during this IPC.
        request = uuid4().hex
        result = _control(window, 'standard_playback', dict(operation='select', request_id=request,
                                                          account=account, retry_of=parent))
        if result.get('request_id') != request:
            return None
        if not still_selected():
            _control(window, 'standard_playback', dict(operation='cancel', request_id=request))
            return None
        window.item_information.pop('episode_binding', None)
        window.item_information.update(request_id=request, selection_policy='exact')
        tried = window._standard_options.get('failed_sources', ())
        window._standard_options = dict(retry_of=parent, local_bt=alternative.type == 'Torrent',
                                        failed_sources=(*tried, session.key(source)))
        window._restore_key, window.position = key, position
        xbmcgui.Window(10000).setProperty(SELECTION, request)
        return alternative
    except (AttributeError, ImportError, IndexError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None  # No second attempt on an uncertain admission.


def manual_modal(window, base_modal):
    from lib.utils.kodi.utils import get_addon_handle
    monitor = xbmc.Monitor()
    window._auto_select_pending = bool(window.item_information.get('auto_select_sources') is True
                                       and getattr(window, 'source_session', None))
    alternative = None
    while not monitor.abortRequested():
        if not selection_current(window):
            return False
        if alternative is not None:
            source, alternative = alternative, None
        else:
            window._selection_locked = False
            window._pending_selection = None
            window.setProperty("instant_close", "false")
            window.setProperty("resolving", "false")
            if getattr(window, 'source_session', None) is None:
                base_modal()
            else:
                window._run_progressive_window()
            source = window._pending_selection
            window._auto_select_pending = False
        if source is None or not selection_current(window):
            if getattr(window, 'source_pump', None):
                window.source_pump.cancel()
                window.source_session.cancel()
            return False
        # A prior error belongs only to that attempt. In particular, cancelling
        # the next file chooser must return to a clean source list.
        window.last_error = ''
        window._failed_source = None
        from lib.clients.owned_sources import OwnedFile, play_selected
        from lib.utils.player.next_source_picker import watch_submission
        view = getattr(window, '_picker_view', None)
        if isinstance(source, OwnedFile):
            request = {}
            if play_selected(window, source, request_sink=request):
                remembered_choice(window, source)
                watch_submission(_transport(window), request.get('request_id'), window.item_information, view)
                return True
            if not selection_current(window):
                return False
            window.source_session.reopen()
            continue
        request_id = window.item_information.get('request_id')
        def still_selected():
            return bool(request_id and selection_current(window) and not monitor.abortRequested()
                        and window.item_information.get('request_id') == request_id
                        and xbmcgui.Window(10000).getProperty(SELECTION) == request_id)

        def current_request():
            try:
                return still_selected() and _control(window, 'standard_playback',
                    dict(operation='current', request_id=request_id)).get('current') is True
            except (AttributeError, OSError, ValueError, RuntimeError):
                return False

        def retire():
            if not current_request():
                return False
            try:
                result = _control(window, 'standard_playback', dict(operation='cancel', request_id=request_id))
                return result.get('cancelled') is True and still_selected()
            except (AttributeError, OSError, ValueError, RuntimeError):
                return False

        handoff = None
        failure = None
        stage = 'source'
        offline = getattr(window, '_standard_options', {}).get('offline_115') is True
        try:
            identity = selected_identity(str(source.guid or source.url or source.infoHash))
            options = getattr(window, '_standard_options', {})
            provider_files = False
            if source.type in ('Debrid', 'Torrent') and getattr(source, 'debridType', ''):
                from lib.utils.debrid.debrid_utils import PROVIDER_FILE_TYPES
                provider_files = source.debridType in PROVIDER_FILE_TYPES
            if source.type not in ('Direct', 'Stremio', 'Torrent') and not provider_files:
                raise UnsupportedPlayback('无法播放，请换源。')
            subtitle_data = compact_subtitle_data(window.item_information)
            subtitle_data['source_title'] = getattr(source, 'title', '')
            from lib.clients.catalog_providers import provider_for
            if provider_for(source):
                if getattr(source, 'shareFailure', '') == 'share_revoked' and _retry_allowed(window):
                    from lib.sources.one_retry import known_revocation
                    revoked = known_revocation(window, source)
                    if revoked:
                        raise revoked
                from bobbi_catalog.identity import media_key
                tv = window.item_information.get('tv_data') or {}
                subtitle_data['_share'] = dict(locator=source.url, guid=source.guid, title=source.title,
                    size=source.size, account=window.item_information['_account'],
                    media=media_key((window.item_information.get('ids') or {}).get('tmdb_id'),
                        window.item_information.get('mode'), tv.get('season'), tv.get('episode')))
            manual = options.get('manual')
            match_subtitle = not manual and not options.get('subtitle_download')
            prepared_direct = source.type == 'Direct' and bool(getattr(source, 'preparedResourceId', ''))
            # Registration already carries the verified file's subtitle context.
            # Skip a separate owner call while Kodi may still be stopping the previous video.
            if match_subtitle and source.type != 'Torrent' and (not prepared_direct or '_share' in subtitle_data):
                _control(window, 'standard_playback', dict(operation='subtitle_start', request_id=request_id,
                                               data=subtitle_data))
            if provider_files:
                try:
                    data = _provider_file(window, source, options.get('pack_select', False), current_request)
                except Cancelled:
                    raise
                except Exception:
                    raise ValueError('PROVIDER_FILE_UNAVAILABLE') from None
                if not current_request():
                    return False
                if data and data.get('provider_file_key'):
                    identity = selected_identity(identity + ':' + data['provider_file_key'])
            elif source.type == 'Torrent':
                prepared = getattr(window, 'prepared_session', None)
                if offline:
                    if _offline_candidate(window, source) != options['offline_choice']:
                        raise ValueError('OFFLINE_SOURCE_CHANGED')
                    source_data = window._ensure_playback_info(source, offline_115=True)
                elif options.get('local_bt'):
                    prepared = None
                    source_data = window._ensure_playback_info(source, local_bt=True)
                elif prepared is not None:
                    source_data = window._ensure_playback_info(source, defer_prepared=True)
                else:
                    source_data = window._ensure_playback_info(source)
                if not source_data:
                    raise ValueError('SELECTED_SOURCE_UNRESOLVED')
                if options.get('retry_of'):
                    if not str(source_data.get('url', '')).startswith('plugin://plugin.video.bobbi.torrent/'):
                        raise ValueError('ALTERNATIVE_REQUIRES_STOCK_BT')
                    source_data['_auto_local_fallback'] = True
                if str(source_data.get('url', '')).startswith('plugin://plugin.video.bobbi.torrent/'):
                    # The picker already built the signed-in profile's exact adapter
                    # request, including its episode binding. Never resolve the raw
                    # card a second time through the optional companion.
                    from lib.stock_player import resolve_bt_selection
                    source_data.update(request_id=request_id, _account=window.item_information['_account'])
                    if offline:
                        source_data['_offline_choice'] = options['offline_choice']
                    def bt_call(action, body, *, timeout=None):
                        return _control(window, action, body, timeout=timeout)
                    def renew_115(current, cancelled):
                        from bobbi_platform.account_dialog import profile_dialog
                        from bobbi_platform.cloud_ui import renew_offline_login
                        from bobbi_platform.pan_115_accounts import projected
                        transport = _transport(window)
                        if not transport or not transport[0] or not callable(transport[2]):
                            return False
                        def selected():
                            return (current() and window.prepared_session is prepared
                                    and _offline_candidate(window, source) == options['offline_choice'])
                        return renew_offline_login(profile_dialog(xbmcgui.Dialog(), transport[0]),
                            monitor, transport[2], projected(prepared.account), selected=selected, cancelled=cancelled)
                    data = resolve_bt_selection(source_data, bt_call, lambda: not still_selected(), prepared,
                                                choose_file=options.get('pack_select', False), offline_115=offline,
                                                renew_115=renew_115 if offline else None)
                    identity = selected_identity(data.get('url') or data['prepared_resource_id'])
                    if options.get('retry_of'):
                        from lib.sources.one_retry import verify_local_file
                        verify_local_file(window, source, data)
                elif offline:
                    raise UnsupportedPlayback('磁力链接无效，请换源。')
                elif not source_data.get('is_torrent', True):
                    data = source_data
                else:
                    identity, resolved = resolve_torrent(source, still_selected, source_data,
                                                        options.get('pack_select', False))
                    data = dict(source_data, **resolved)
                    for flag in ('magnet', 'is_pack', 'is_torrent', 'require_catalog_episode_binding'):
                        data.pop(flag, None)
            elif prepared_direct:
                # resolve_selected below owns the fresh ID/path/size check and
                # the only usable address. Do not issue a throwaway URL here.
                data = window._ensure_playback_info(source, defer_prepared=True)
            else:
                data = window._ensure_playback_info(source)
            if not data:
                raise ValueError('No exact selected direct URL')
            resolved_title = data.get('title')
            data.update(window.item_information)
            if subtitle_data.get('_share'):
                from bobbi_core.share_failure import tuple_hash
                data['_share_selection'] = tuple_hash(subtitle_data['_share'])
            data['title'] = data.get('title') or resolved_title
            from lib.services.standard_playback import resolve_selected
            if not match_subtitle:
                data['_manual_subtitles'] = True
            stage = 'verify'
            data = resolve_selected(data, lambda: not still_selected(),
                                    session=getattr(window, 'prepared_session', None))
            stage = 'subtitle'
            if match_subtitle and source.type == 'Torrent':
                _control(window, 'standard_playback', dict(operation='subtitle_start', request_id=request_id,
                                                    data=compact_subtitle_data(data)))
            if manual:
                manual.apply(data)
            elif options.get('subtitle_download'):
                from lib.clients.subtitle.submanager import SubtitleManager
                paths = SubtitleManager(data, lambda *a, **k: None).fetch_subtitles()
                if paths:
                    data['subtitles_path'] = paths
            if not still_selected():
                return False
            stage = 'register'
            from bobbi_platform.kodi import apply_registration, resume_position
            registration = compact_standard_register_data(data, request_id=request_id)
            if (data.get('prepared_resource_id') and data.get('tv_data')
                    and not data.get('autoplay') and not data.get('playnext_context')):
                # Keep the disk read on the picker, away from the playback owner.
                registration['_episode_bookmark'] = None
                if not data.get('_bobbi_start_over') and not any(resume_position(data)):
                    from lib.cinema.episode_resume import bookmark
                    root = getattr(getattr(window, 'prepared_session', None), 'root', None)
                    registration['_episode_bookmark'] = bookmark(data, profile_root=root)
            accepted = _control(window, 'standard_playback', dict(operation='register', request_id=request_id,
                                                                  data=registration))
            if not accepted.get('accepted'):
                if offline:
                    raise ValueError('PLAYBACK_REGISTRATION_REJECTED')
                return False
            stage = 'handoff'
            apply_registration(data, accepted)
            def ready():
                return (still_selected() and (not manual or manual.current(data))
                        and current_request() and still_selected())
            # Manual single handoff; no background retry or claim of startup.
            handle = -1 if window.item_information.get('direct_playback_handoff') else get_addon_handle()
            handoff = standard_handoff(identity, handle, ready=ready)
            result = handoff.submit(identity, data)
            if result['opened']:
                window.resolved = True
                remembered_choice(window, source)
                watch_submission(_transport(window), request_id, window.item_information, view)
                return True
            if still_selected():
                _control(window, 'standard_playback', dict(operation='cancel', request_id=request_id))
            return False
        except Cancelled:
            # User cancellation is not a failure or permission to switch.
            if not retire():
                return False
            if offline:
                xbmcgui.Dialog().notification(addon_po_string('plugin.video.bobbi', 92322), addon_po_string('plugin.video.bobbi', 92321), sound=False)
            window._restore_position = window.position
            if getattr(window, 'source_session', None):
                window.source_session.reopen()
            continue
        except TorrServerError as error:
            window.last_error = engine_message(error.code)
        except UnsupportedPlayback as error:
            window.last_error = str(error)
            failure = error
        except (ValueError, OSError, RuntimeError) as error:
            if not current_request():
                return False
            if handoff is not None and handoff.state == 'submission_unknown':
                # The command may have reached Kodi. Never obscure a new
                # video with a blocking dialog or replay the handoff.
                window.last_error = '请打开播放菜单查看状态。'
                notify = getattr(xbmcgui.Dialog(), 'notification', None)
                if notify:
                    notify('波比 TV', window.last_error, time=4500, sound=False)
                return False
            if offline:
                window.last_error = _offline_failure(stage, error)
            else:
                window.last_error = _share_error_message(error, window, source) or '片源解析失败，请重试或选择其他片源。'
                failure = error
        if stage == 'source' and failure is not None:
            alternative = _try_alternative(window, source, failure, monitor, still_selected, current_request)
            if alternative is not None:
                continue
        if not retire():
            return False
        # The source list can change while the resolver or dialog is open.
        # Retain only the failed card's presentation key, never an alternative.
        window._failed_source = (getattr(window, '_restore_key', None) or str(id(source)), window.last_error)
        if getattr(window, 'source_session', None) is None:
            xbmcgui.Dialog().ok('片源暂不可用', window.last_error)
        # Preserve the actual candidate pool and user's position on retry.
        window._restore_position = window.position
        if getattr(window, 'source_session', None):
            window.source_session.reopen()
    return False
