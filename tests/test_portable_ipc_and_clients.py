"""Regression tests for CE2242 hotfix: standard-Kodi IPC compaction, ShareError messaging, and empty client hosts."""
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

from bobbi_platform.playback import (
    Handoff,
    STANDARD_IPC_BUDGET_BYTES,
    compact_standard_register_data,
    compact_subtitle_data,
)
from bobbi_platform.runtime import MAX_MESSAGE_BYTES, encode_message


ROOT = Path(__file__).resolve().parents[1]


def _large_cast(count=98):
    return [
        {
            'adult': False,
            'gender': 2,
            'id': 10000 + i,
            'known_for_department': 'Acting',
            'name': f'Actor Name Number {i:03d}',
            'original_name': f'Actor Original Name {i:03d}',
            'popularity': 42.125,
            'profile_path': f'/profileImageHashExample{i:04d}abcdef.jpg',
            'cast_id': i + 1,
            'character': f'Supporting Character Role {i:03d}',
            'credit_id': f'52fe4250c3a36847f8014{i:04d}',
            'order': i,
        }
        for i in range(count)
    ]


def _movie_item_info(cast_count=98):
    return {
        'tv_data': {},
        'ids': {'tmdb_id': '245891', 'tvdb_id': '', 'imdb_id': 'tt2911666'},
        'mode': 'movies',
        'query': '疾速追杀',
        'media_type': 'movie',
        'rescrape': False,
        'auto_select_sources': False,
        'direct_playback_handoff': True,
        'poster': 'https://image.tmdb.org/t/p/w500/poster.jpg',
        'fanart': 'https://image.tmdb.org/t/p/original/fanart.jpg',
        'clearlogo': 'https://image.tmdb.org/t/p/original/logo.png',
        'overview': '退休杀手约翰·威克在痛失爱妻与爱犬后重出江湖。' * 12,
        'clearart': 'https://assets.fanart.tv/fanart/movies/245891/clearart.png',
        'keyart': '',
        'banner': 'https://assets.fanart.tv/fanart/movies/245891/banner.jpg',
        'landscape': 'https://assets.fanart.tv/fanart/movies/245891/landscape.jpg',
        'title': '疾速追杀',
        'original_title': 'John Wick',
        'genres': ['Action', 'Thriller'],
        'countries': ['US'],
        'year': 2014,
        'runtime': 101,
        'first_air_date': '',
        'genre_ids': [28, 53],
        'tmdb_id': '245891',
        'tvdb_id': '',
        'vote_average': 7.45,
        'vote_count': 19500,
        'popularity': 88.5,
        'cast': _large_cast(cast_count),
        'catalog_aliases': [f'John Wick Alias {i}' for i in range(40)],
        'display_title': '疾速追杀',
        'display_subtitle': '2014 · 101分钟',
    }


def _encoded_size(operation, request_id, data):
    return len(
        encode_message(
            {
                'action': 'standard_playback',
                'body': {
                    'operation': operation,
                    'request_id': request_id,
                    'data': data,
                },
            }
        )
    )


def test_compact_helpers_keep_large_cast_movies_well_under_ipc_limit():
    info = _movie_item_info(98)
    acct = {'account_id': '115:' + 'e' * 64, 'epoch': 1, 'authenticated': True}
    share = {
        'locator': 'am6bqqdocs://C45/2754902933081341279',
        'guid': 'qqdocs:C45:2754902933081341279',
        'title': 'John.Wick.2014.2160p.BluRay.REMUX.HEVC.DTS-HD.MA.5.1-FGT.mkv',
        'size': 49440373378,
        'account': acct,
        'media': 'movies:245891:0:0',
    }
    raw = dict(
        info,
        request_id='a' * 32,
        _account=acct,
        _share=share,
        direct_source={
            'provider': 'qqdocs',
            'guid': share['guid'],
            'locator': share['locator'],
            'title': share['title'],
            'size': share['size'],
        },
        source_title=share['title'],
        type='Direct',
        indexer='115 资源目录',
        url='http://127.0.0.1:56693/stream/' + 'f' * 32 + '/video.mkv',
        description=info['overview'],
        is_torrent=False,
        is_pack=False,
        stream_subtitles=[{'url': f'https://subs.example/{i}.srt', 'lang': 'zh'} for i in range(60)],
    )
    assert _encoded_size('register', 'a' * 32, raw) > MAX_MESSAGE_BYTES

    sub = compact_subtitle_data(raw)
    assert 'cast' not in sub and 'catalog_aliases' not in sub
    assert sub['_account'] == acct
    assert sub['_share'] == share
    assert sub['ids'] == info['ids']
    assert sub['source_title'] == share['title']
    assert _encoded_size('subtitle_start', 'a' * 32, sub) < 2048

    reg = compact_standard_register_data(raw, request_id='a' * 32)
    assert 'cast' in raw  # Original dict is never mutated.
    assert 'cast' not in reg and 'catalog_aliases' not in reg
    assert reg['url'] == raw['url']
    assert reg['request_id'] == 'a' * 32
    assert reg['_account'] == acct
    assert reg['_share'] == share
    assert reg['direct_source'] == raw['direct_source']
    assert reg['ids'] == info['ids']
    assert _encoded_size('register', 'a' * 32, reg) <= STANDARD_IPC_BUDGET_BYTES
    assert _encoded_size('register', 'a' * 32, reg) < MAX_MESSAGE_BYTES


def test_compact_register_data_drops_extreme_cosmetic_bloat_under_budget():
    raw = dict(
        _movie_item_info(120),
        request_id='b' * 32,
        _account={'account_id': '115:' + '1' * 64, 'epoch': 2, 'authenticated': True},
        url='http://127.0.0.1:56693/stream/' + 'c' * 32 + '/video.mkv',
        title='Dune: Part Two',
        source_title='Dune.Part.Two.2024.2160p.mkv',
        overview='A' * 40000,
        description='B' * 40000,
        stream_subtitles=[{'url': 'https://subs.example/' + ('x' * 300) + f'{i}.srt'} for i in range(100)],
    )
    reg = compact_standard_register_data(raw, request_id='b' * 32)
    assert _encoded_size('register', 'b' * 32, reg) <= STANDARD_IPC_BUDGET_BYTES
    assert reg['url'] == raw['url']
    assert reg['request_id'] == 'b' * 32
    assert reg['_account'] == raw['_account']
    assert reg['title'] == 'Dune: Part Two'


def _load_portable_with_real_ipc_limit(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'addons/plugin.video.bobbi'))
    monkeypatch.syspath_prepend(str(ROOT / 'addons/script.module.bobbi.core/lib'))
    monkeypatch.syspath_prepend(str(ROOT / 'addons/script.module.bobbi.catalog/lib'))
    state = SimpleNamespace(aborted=False, dialogs=[], opened=[], window_props={}, sent=[])
    xbmc = ModuleType('xbmc')
    xbmc.Monitor = lambda: SimpleNamespace(abortRequested=lambda: state.aborted)
    gui = ModuleType('xbmcgui')
    gui.Dialog = lambda: SimpleNamespace(ok=lambda *args: state.dialogs.append(args))
    global_window = SimpleNamespace(
        getProperty=lambda key: state.window_props.get(key, ''),
        setProperty=lambda key, value: state.window_props.update({key: value}),
        clearProperty=lambda key: state.window_props.pop(key, None),
    )
    gui.Window = lambda _id: global_window
    monkeypatch.setitem(sys.modules, 'xbmc', xbmc)
    monkeypatch.setitem(sys.modules, 'xbmcgui', gui)
    utils = ModuleType('lib.utils.kodi.utils')
    utils.get_addon_handle = lambda: -1
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', utils)

    spec = importlib.util.spec_from_file_location(
        '_bobbi_portable_ipc_test',
        ROOT / 'addons/plugin.video.bobbi/lib/portable.py',
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    from bobbi_platform.standard_session import StandardSession
    account = {'account_id': '115:' + 'a' * 64, 'authenticated': True, 'epoch': 1}
    actor = StandardSession(
        SimpleNamespace(
            is_current=lambda value: value == account,
            require_current=lambda *args, **kwargs: None,
        )
    )

    def strict_call(action, body):
        raw = encode_message({'action': action, 'body': body})
        if len(raw) > MAX_MESSAGE_BYTES:
            raise ValueError('Local request too large')
        state.sent.append((action, body.get('operation'), len(raw)))
        if action == 'account_status':
            return dict(account)
        if body['operation'] == 'subtitle_start':
            return {'state': 'pending'}
        return actor.dispatch(body)

    monkeypatch.setattr(module, 'call', strict_call)
    monkeypatch.setattr('bobbi_platform.runtime.call', strict_call)
    monkeypatch.setattr(
        module,
        'standard_handoff',
        lambda identity, handle, **kwargs: Handoff(
            identity,
            handle,
            lambda *args: state.opened.append(('resolve', args)),
            lambda url, item: state.opened.append(('play', url, item)),
            lambda url, data: (url, dict(data)),
            **kwargs,
        ),
    )
    return module, state


def test_portable_manual_modal_succeeds_for_john_wick_large_cast_under_real_16kb_ipc(monkeypatch):
    module, state = _load_portable_with_real_ipc_limit(monkeypatch)
    chosen = SimpleNamespace(
        type='Direct',
        indexer='115 资源目录',
        guid='qqdocs:C45:2754902933081341279',
        url='am6bqqdocs://C45/2754902933081341279',
        title='John.Wick.2014.2160p.BluRay.REMUX.HEVC.DTS-HD.MA.5.1-FGT.mkv',
        size=49440373378,
        infoHash='',
        debridType='',
        requiresCatalogEpisodeProof=False,
        preparedResourceId='',
        directCloudKey='',
        isPack=False,
    )
    pending = [chosen]
    win = SimpleNamespace(
        _selection_locked=False,
        _pending_selection=None,
        _auto_select_pending=False,
        item_information=_movie_item_info(98),
        last_error='',
        position=0,
        resolved=False,
        source_session=None,
        source_pump=None,
        setProperty=lambda *args: None,
        close=lambda: None,
        _ensure_playback_info=lambda src: {
            'type': 'Direct',
            'indexer': src.indexer,
            'url': 'http://127.0.0.1:56693/stream/' + 'f' * 32 + '/video.mkv',
            'title': '疾速追杀',
            'source_title': src.title,
            'is_torrent': False,
            'is_pack': False,
            'description': '长简介' * 120,
        },
    )

    def modal():
        if pending:
            module.queue_selected(win, pending.pop(0))

    assert module.manual_modal(win, modal) is True
    assert state.dialogs == []
    assert len(state.opened) == 1
    assert state.opened[0][0] == 'play'
    assert any(op == 'subtitle_start' and size <= MAX_MESSAGE_BYTES for _, op, size in state.sent)
    assert any(op == 'register' and size <= MAX_MESSAGE_BYTES for _, op, size in state.sent)


def test_portable_manual_modal_surfaces_share_error_message(monkeypatch):
    module, state = _load_portable_with_real_ipc_limit(monkeypatch)
    from bobbi_catalog.api import ShareError
    from bobbi_core.share_failure import message as share_message

    chosen = SimpleNamespace(
        type='Direct',
        indexer='115 资源目录',
        guid='qqdocs:C45:2754902933081341279',
        url='am6bqqdocs://C45/2754902933081341279',
        title='John.Wick.2014.2160p.mkv',
        size=49440373378,
        infoHash='',
        debridType='',
        requiresCatalogEpisodeProof=False,
        preparedResourceId='',
        directCloudKey='',
        isPack=False,
    )
    pending = [chosen, None]
    win = SimpleNamespace(
        _selection_locked=False,
        _pending_selection=None,
        _auto_select_pending=False,
        item_information=_movie_item_info(5),
        last_error='',
        position=0,
        resolved=False,
        source_session=None,
        source_pump=None,
        setProperty=lambda *args: None,
        close=lambda: None,
        _ensure_playback_info=lambda _src: (_ for _ in ()).throw(ShareError('login_required')),
    )

    def modal():
        if pending:
            item = pending.pop(0)
            if item is not None:
                module.queue_selected(win, item)

    assert module.manual_modal(win, modal) is False
    assert state.dialogs == [('片源暂不可用', share_message('login_required'))]


def test_stock_player_compacts_large_cast_before_16kb_ipc(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'addons/plugin.video.bobbi'))
    monkeypatch.syspath_prepend(str(ROOT / 'addons/script.module.bobbi.core/lib'))
    utils = ModuleType('lib.utils.kodi.utils')
    utils.get_addon_handle = lambda: -1
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', utils)

    spec = importlib.util.spec_from_file_location(
        '_bobbi_stock_player_ipc_test',
        ROOT / 'addons/plugin.video.bobbi/lib/stock_player.py',
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    sent, opened = [], []
    account = {'account_id': '115:' + '9' * 64, 'authenticated': True, 'epoch': 1}

    def strict_call(action, body, timeout=3):
        raw = encode_message({'action': action, 'body': body})
        if len(raw) > MAX_MESSAGE_BYTES:
            raise ValueError('Local request too large')
        sent.append((action, body.get('operation'), len(raw)))
        if action == 'account_status':
            return dict(account)
        if body['operation'] == 'register':
            return {'accepted': True}
        if body['operation'] == 'current':
            return {'current': True}
        return {'state': 'ok'}

    monkeypatch.setattr(
        module,
        'standard_handoff',
        lambda identity, handle, **kwargs: Handoff(
            identity,
            handle,
            lambda *args: opened.append(('resolve', args)),
            lambda url, item: opened.append(('play', url)),
            lambda url, data: url,
            **kwargs,
        ),
    )

    player = module.JacktookPLayer(prepared_session=None, host_call=strict_call)
    payload = dict(
        _movie_item_info(98),
        url='http://127.0.0.1:56693/stream/' + 'd' * 32 + '/video.mkv',
        source_title='Dune.Part.Two.2024.2160p.mkv',
    )
    player.run(payload)
    assert player._resolution_answered is True
    assert len(opened) == 1
    assert any(op == 'subtitle_start' and size <= MAX_MESSAGE_BYTES for _, op, size in sent)
    assert any(op == 'register' and size <= MAX_MESSAGE_BYTES for _, op, size in sent)


def test_build_prowlarr_and_other_clients_handle_unset_none_host_without_invalid_scheme(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'addons/plugin.video.bobbi'))
    notices = []
    translations = {
        30221: '尚未提供客户端密钥：',
        30223: '请先完成配置：',
        30258: '%s 主机地址无效，请使用 http:// 或 https://',
    }
    kodi_utils = ModuleType('lib.utils.kodi.utils')
    kodi_utils.get_setting = lambda key, default=None: default
    kodi_utils.notification = lambda msg, *args, **kwargs: notices.append(msg)
    kodi_utils.translation = lambda msg_id: translations[msg_id]
    kodi_settings = ModuleType('lib.utils.kodi.settings')
    kodi_settings.get_int_setting = lambda key, default=0: default
    gen_utils = ModuleType('lib.utils.general.utils')
    gen_utils.Indexer = SimpleNamespace(
        JACKETT='Jackett',
        PROWLARR='Prowlarr',
        JACKGRAM='Jackgram',
        ZILEAN='Zilean',
        BURST='Burst',
        EASYNEWS='Easynews',
        EXTERNAL_SCRAPER='External Scraper',
    )
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', kodi_utils)
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.settings', kodi_settings)
    monkeypatch.setitem(sys.modules, 'lib.utils.general.utils', gen_utils)
    for mod_name, cls_name in (
        ('lib.clients.prowlarr', 'Prowlarr'),
        ('lib.clients.jackett', 'Jackett'),
        ('lib.clients.jackgram.client', 'Jackgram'),
        ('lib.clients.zilean', 'Zilean'),
    ):
        stub = ModuleType(mod_name)
        setattr(stub, cls_name, lambda *args, _n=cls_name, **kwargs: (_n, args, kwargs))
        monkeypatch.setitem(sys.modules, mod_name, stub)

    spec = importlib.util.spec_from_file_location(
        '_bobbi_clients_utils_test',
        ROOT / 'addons/plugin.video.bobbi/lib/utils/clients/utils.py',
    )
    client_utils = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client_utils)

    # Empty/unset setting returns None (as capture_settings does when default is omitted).
    empty_getter = lambda key, default=None: None
    assert client_utils.build_prowlarr_client(settings_getter=empty_getter) is None
    assert client_utils.build_jackgram_client(settings_getter=empty_getter) is None
    assert client_utils.build_zilean_client(settings_getter=empty_getter) is None
    assert notices == [
        '请先完成配置：: Prowlarr',
        '请先完成配置：: Jackgram',
        '请先完成配置：: Zilean',
    ]
    assert all('主机地址无效' not in msg for msg in notices)

    # Genuinely malformed non-empty host still triggers #30258.
    notices.clear()
    bad_getter = lambda key, default=None: '192.168.1.10:9696' if key == 'prowlarr_host' else None
    assert client_utils.build_prowlarr_client(settings_getter=bad_getter) is None
    assert notices == ['Prowlarr 主机地址无效，请使用 http:// 或 https://']

    # Valid host + key constructs Prowlarr client cleanly.
    notices.clear()
    good_vals = {'prowlarr_host': 'http://127.0.0.1', 'prowlarr_apikey': 'secret', 'prowlarr_port': '9696'}
    good_getter = lambda key, default=None: good_vals.get(key, default)
    built = client_utils.build_prowlarr_client(settings_getter=good_getter)
    assert built is not None and built[0] == 'Prowlarr'
    assert notices == []
